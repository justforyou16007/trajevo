"""The host side of the direction environments: what ``trajevo-env`` talks to.

A direction environment (one long agent session) collects material and writes tasks in its
work dir; it asks this service to **check** a task and to **calibrate** it. The service never
lets the session touch containers: it snapshots the task, converts it to the internal format,
runs every check, hands it to the execution side and grades the attempts (``calibrate``),
then writes a report back into the work dir for the author to act on.

HTTP on 127.0.0.1 (a container reaches it through ``host.docker.internal``), one bearer token
per direction, every route below ``/d/<direction>/``:

```
GET  status                  targets, every task's rounds and verdicts, running jobs
POST check      {"task"}     the task's problems (nothing is kept)
POST calibrate  {"task"}     {"job", "round"} or {"problems"}; one round at a time per task
GET  jobs/<job>              {"state": "running"|"done"|"failed", "verdict", "why", "report"}
```

```
<iter>/directions/<d>/
  work/                       the session's work dir (materials/, tasks/, reports/)
  rounds/<task>/r<k>/{snapshot/, staged/, handoff/, cal/}   what was calibrated, exactly
  state.json                  tasks -> rounds -> verdicts
```
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import web

from trajevo.agent import fill, minimal_env
from trajevo.calibrate import ACCEPTED, CALIBRATION, Calibrator, IncompleteRound
from trajevo.config import Config
from trajevo.directions import Direction
from trajevo.fsutil import FILE, copy_tree, is_link, read_json, remove_tree, walk_tree, write_json
from trajevo.generate import DOCKERFILE, RUBRIC, check_env, handoff, material_usage, mcp_smoke, type_problems, usage_problems
from trajevo.harbor import TASK_NAME, layout_problems, material_uses, source_problems, stage
from trajevo.leakage import LeakageIndex, check_task
from trajevo.pipeline import MANIFEST, check_materials

log = logging.getLogger(__name__)

RUNNING, DONE, FAILED = "running", "done", "failed"


@dataclass(frozen=True)
class DirectionLayout:
    root: Path  # <iter>/directions/<d>

    work = property(lambda self: self.root / "work")
    materials = property(lambda self: self.root / "work" / "materials")
    tasks = property(lambda self: self.root / "work" / "tasks")
    reports = property(lambda self: self.root / "work" / "reports")
    state_file = property(lambda self: self.root / "state.json")
    session = property(lambda self: self.root / "session")

    def round(self, task: str, k: int) -> Path:
        return self.root / "rounds" / task / f"r{k}"


class DirectionService:
    """One direction: its tasks, rounds and calibration jobs."""

    def __init__(self, config: Config, direction: Direction, lay: DirectionLayout, calibrator: Calibrator,
                 index: Callable[[], LeakageIndex]) -> None:
        self.config, self.direction, self.lay, self.calibrator = config, direction, lay, calibrator
        self.index = index
        self.token = secrets.token_urlsafe(24)
        self.jobs: dict[str, dict[str, Any]] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()
        self.state: dict[str, Any] = read_json(lay.state_file) if lay.state_file.exists() else {"tasks": {}}

    # --- state ------------------------------------------------------------------------------------
    def _save(self) -> None:
        write_json(self.lay.state_file, self.state)

    def task_state(self, name: str) -> dict[str, Any]:
        return self.state["tasks"].setdefault(name, {"rounds": [], "status": "open"})

    def n_accepted(self) -> int:
        return sum(t.get("status") == ACCEPTED for t in self.state["tasks"].values())

    def status(self) -> dict[str, Any]:
        hub = self.config.hub
        return {
            "direction": self.direction.id, "title": self.direction.title,
            "target_accepted": hub.tasks_per_direction, "accepted": self.n_accepted(),
            "max_tasks": hub.max_tasks_per_direction, "max_rounds_per_task": hub.max_rounds + 1,
            "tasks": {name: {"status": t.get("status"), "rounds": [
                {k: r.get(k) for k in ("round", "verdict", "why", "pass_rate", "mean_ratio", "job")}
                for r in t.get("rounds", [])]} for name, t in sorted(self.state["tasks"].items())},
            "running": sorted(j for j, rec in self.jobs.items() if rec["state"] == RUNNING),
        }

    def busy(self) -> bool:
        return any(rec["state"] == RUNNING for rec in self.jobs.values())

    async def wait_idle(self) -> None:
        pending = [t for t in self.tasks.values() if not t.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # --- checks -----------------------------------------------------------------------------------
    def _smoke_runner(self, staged: Path) -> Callable[[Path, list[str]], int] | None:
        """MCP servers are the author's code: with ``grading.runtime_command`` they are tried
        in the task's runtime (offline, its container), not on this machine."""
        command = self.config.grading.runtime_command
        if not command:
            return None
        dockerfile = staged / DOCKERFILE

        def runner(root: Path, argv: list[str]) -> int:
            variables = {"python": sys.executable, **self.config.template_vars, "dir": str(root),
                         "dockerfile": str(dockerfile) if dockerfile.is_file() else ""}
            full = [fill(arg, variables) for arg in command] + ["--", *argv]
            try:
                return subprocess.run(full, cwd=root, env=minimal_env(self.config.executor.env_passthrough),
                                      capture_output=True, timeout=900).returncode
            except subprocess.TimeoutExpired:
                return 124

        return runner

    def check_dir(self, task: Path, staged: Path, name: str) -> tuple[list[str], list[dict[str, Any]]]:
        """Every check of a task (Harbor layout ``task``), staging it at ``staged``."""
        links = [rel for rel, _, kind in walk_tree(task) if kind != FILE]
        if is_link(task) or links:
            return [f"the task may only hold regular files and directories (links: {links[:5] or [task.name]})"], []
        problems = layout_problems(task, name)
        if problems:
            return problems, []
        try:
            stage(task, staged, name)
        except (OSError, ValueError) as exc:
            return [f"cannot read the task: {exc}"], []
        problems = check_env(staged, self.config.agents.harness_files, expected_id=name)
        if problems:
            return problems, []
        problems = type_problems(staged, self.direction.task_type())
        problems += check_materials(self.lay.materials, self.config.collect.max_reference_share) \
            if (self.lay.materials / MANIFEST).is_file() else [f"materials/{MANIFEST} is missing (see the collect skill)"]
        problems += source_problems(task, self.lay.materials)
        uses = material_uses(task)
        if not uses:
            problems.append("task.toml [[metadata.data_sources]] declares no real file: at least one file of the "
                            "task must be a collected material (use as_is or excerpt, with its material path)")
        usage = material_usage(staged, self.lay.materials, uses)
        problems += usage_problems(usage)
        if problems:
            return problems, usage
        problems = mcp_smoke(staged, runner=self._smoke_runner(staged))
        if problems:
            return problems, usage
        return check_task(staged, self.index(), self.config.leakage)["reasons"], usage

    def _name(self, raw: Any) -> str:
        name = Path(str(raw or "").replace("\\", "/").rstrip("/")).name
        if not re.match(TASK_NAME, name):
            raise ValueError(f"task {raw!r}: give the name of a directory under tasks/ (lowercase, digits, '-')")
        path = self.lay.tasks / name
        if is_link(path) or not path.is_dir():
            raise ValueError(f"tasks/{name} is not a directory")
        return name

    async def check(self, raw: Any) -> dict[str, Any]:
        name = self._name(raw)
        staged = self.lay.root / "checks" / f"{name}-{secrets.token_hex(4)}"
        try:
            problems, usage = await asyncio.to_thread(self.check_dir, self.lay.tasks / name, staged, name)
        finally:
            await asyncio.to_thread(remove_tree, staged)
        return {"task": name, "ok": not problems, "problems": problems, "materials": usage}

    # --- calibration ------------------------------------------------------------------------------
    async def calibrate(self, raw: Any) -> dict[str, Any]:
        name = self._name(raw)
        hub = self.config.hub
        async with self._lock:
            running = next((j for j, rec in self.jobs.items() if rec["task"] == name and rec["state"] == RUNNING), None)
            if running:
                return {"task": name, "job": running, "round": self.jobs[running]["round"], "already_running": True}
            state = self.task_state(name)
            if state.get("status") == ACCEPTED:
                return {"task": name, "problems": ["this task is accepted already; write a new task instead"]}
            if len(state["rounds"]) > hub.max_rounds:
                return {"task": name, "problems": [f"this task used its {hub.max_rounds + 1} calibration rounds; "
                                                   "write a new task instead"]}
            started = [n for n, t in self.state["tasks"].items() if t.get("rounds")]
            if name not in started and len(started) >= hub.max_tasks_per_direction:
                return {"task": name, "problems": [f"this direction calibrated {len(started)} tasks already (at most "
                                                   f"{hub.max_tasks_per_direction})"]}
            k = len(state["rounds"])
            base = self.lay.round(name, k)
            await asyncio.to_thread(remove_tree, base)
            await asyncio.to_thread(copy_tree, self.lay.tasks / name, base / "snapshot")
            problems, usage = await asyncio.to_thread(self.check_dir, base / "snapshot", base / "staged", name)
            if problems:
                await asyncio.to_thread(remove_tree, base)
                if not state["rounds"]:
                    self.state["tasks"].pop(name, None)
                return {"task": name, "problems": problems}
            job = f"{name}-r{k}-{secrets.token_hex(3)}"
            state["rounds"].append({"round": k, "job": job, "verdict": None, "materials": usage})
            state["status"] = "calibrating"
            self._save()
            self._start(job, name, k)
        return {"task": name, "job": job, "round": k}

    def _start(self, job: str, name: str, k: int) -> None:
        self.jobs[job] = {"task": name, "round": k, "state": RUNNING}
        self.tasks[job] = asyncio.create_task(self._run(job, name, k))

    def resume(self) -> None:
        """After a restart: finished rounds answer ``wait`` again; rounds that were calibrating
        run again (their finished parts are kept)."""
        for name, state in self.state["tasks"].items():
            for r in state.get("rounds", []):
                if r.get("verdict") is not None:
                    self.jobs[r["job"]] = {"task": name, "round": r["round"], "state": DONE, "verdict": r["verdict"],
                                           "why": r.get("why"), "report": f"reports/{name}/r{r['round']}.md"}
                elif (self.lay.round(name, r["round"]) / "staged").is_dir():
                    self._start(r["job"], name, r["round"])

    def handoff_id(self, name: str, k: int) -> str:
        return hashlib.sha256(f"{self.lay.root.resolve()}|{name}|{k}".encode()).hexdigest()[:16]

    async def _run(self, job: str, name: str, k: int) -> None:
        base = self.lay.round(name, k)
        try:
            if not (base / "handoff" / "handoff.json").is_file():
                await asyncio.to_thread(handoff, base / "staged", base / "handoff", self.handoff_id(name, k))
            report = await self.calibrator.calibrate(base / "staged", base / "handoff", self.handoff_id(name, k),
                                                     base / "cal")
            await asyncio.to_thread(self._author_report, name, k, report)
            async with self._lock:
                state = self.task_state(name)
                entry = next(r for r in state["rounds"] if r["round"] == k)
                entry.update({key: report.get(key) for key in ("verdict", "why", "pass_rate", "mean_ratio")})
                state["status"] = ACCEPTED if report["verdict"] == ACCEPTED else (
                    "rejected" if len(state["rounds"]) > self.config.hub.max_rounds else "open")
                self._save()
            self.jobs[job].update(state=DONE, verdict=report["verdict"], why=report["why"],
                                  report=f"reports/{name}/r{k}.md")
        except Exception as exc:  # noqa: BLE001 - a failed round is reported to the author, never fatal
            if isinstance(exc, IncompleteRound):
                log.warning("calibration %s incomplete: %s", job, exc)
            else:
                log.exception("calibration %s failed", job)
            self.jobs[job].update(state=FAILED, why=f"{exc} (the round is not used up: calibrate again later)"
                                  if isinstance(exc, IncompleteRound) else f"{type(exc).__name__}: {exc}")
            async with self._lock:
                state = self.task_state(name)
                entry = next((r for r in state["rounds"] if r["round"] == k), None)
                if entry is not None:
                    state["rounds"].remove(entry)  # the round is not used up by an infrastructure failure
                state["status"] = "open"
                self._save()

    def job(self, job: str) -> dict[str, Any]:
        if job not in self.jobs:
            raise KeyError(f"no job {job!r}")
        return {"job": job, **self.jobs[job]}

    # --- the report the author reads ----------------------------------------------------------------
    def _author_report(self, name: str, k: int, report: dict[str, Any]) -> None:
        """Written into the author's (untrusted, writable) reports/ dir: any link the author put
        on the way is removed first, so the host never writes through it."""
        cal = self.lay.round(name, k) / "cal"
        for path in (self.lay.reports, self.lay.reports / name, self.lay.reports / name / f"r{k}"):
            if is_link(path) or (path.exists() and not path.is_dir()):
                path.unlink()
        out = self.lay.reports / name
        out.mkdir(parents=True, exist_ok=True)
        try:
            criteria = {c["id"]: c for c in read_json(self.lay.round(name, k) / "staged" / RUBRIC)["items"]}
        except (OSError, KeyError, TypeError, json.JSONDecodeError):
            criteria = {}
        details = out / f"r{k}"
        if details.exists():
            remove_tree(details)
        details.mkdir()
        for attempt in report.get("attempts", []):
            src = cal / "attempts" / str(attempt.get("attempt")) / "transcript.md"
            if src.is_file():
                shutil.copyfile(src, details / f"{attempt['attempt']}.transcript.md")
        if (cal / "oracle" / "out" / "solve.log").is_file():
            shutil.copyfile(cal / "oracle" / "out" / "solve.log", details / "oracle.solve.log")
        for leaf in (out / f"r{k}.json", out / f"r{k}.md"):
            if is_link(leaf):
                leaf.unlink()
        write_json(out / f"r{k}.json", report)
        (out / f"r{k}.md").write_text(render_report(name, k, report, criteria, self.config), encoding="utf-8")


def _scores(block: dict[str, Any] | None, criteria: dict[str, Any]) -> list[str]:
    lines = []
    for s in (block or {}).get("reasons") or []:
        item = criteria.get(s.get("id"), {})
        lines.append(f"- {s.get('id')} ({s.get('score')}/{item.get('max_score', '?')}) {item.get('criterion', '')}: "
                     f"{str(s.get('reason', ''))[:400]}")
    return lines


def render_report(name: str, k: int, report: dict[str, Any], criteria: dict[str, Any], config: Config) -> str:
    c = config.calibrate
    lines = [f"# Calibration of {name}, round {k}: {report['verdict']}", "", report.get("why", ""), "",
             f"Needed: reference solution >= {c.oracle_min}; untouched workspace <= {c.nop_max}; "
             f"solver {c.metric.replace('_', ' ')} in [{c.low}, {c.high}] over {c.attempts} attempts.", "",
             f"## Reference solution: {report['oracle'].get('ratio')}", *(_scores(report["oracle"], criteria)),
             *([f"- problems: {report['oracle'].get('problems')}"] if report["oracle"].get("problems") else []),
             f"- output of solve.sh: r{k}/oracle.solve.log", "",
             f"## Untouched workspace: {report['nop'].get('ratio')}",
             *[line for line in _scores(report["nop"], criteria) if not line.split("(", 1)[1].startswith("0")], ""]
    if report.get("attempts"):
        lines += [f"## Solver attempts: pass rate {report.get('pass_rate')}, mean score {report.get('mean_ratio')}", "",
                  "| attempt | status | score | passed | transcript |", "|---|---|---|---|---|"]
        for a in report["attempts"]:
            lines.append(f"| {a.get('attempt')} | {a.get('status')} | {a.get('ratio')} | {a.get('passed')} | "
                         f"r{k}/{a.get('attempt')}.transcript.md |")
        if report.get("weak_items"):
            lines += ["", "Items the attempts scored below half on:"]
            lines += [f"- {w['id']} ({w['n_attempts']} attempts): {criteria.get(w['id'], {}).get('criterion', '')}"
                      for w in report["weak_items"]]
        for attempt, reasons in (report.get("item_reasons") or {}).items():
            lines += ["", f"### {attempt}"]
            lines += _scores({"reasons": reasons}, criteria)
    return "\n".join(lines) + "\n"


# --- HTTP -------------------------------------------------------------------------------------------


Handler = Callable[[DirectionService, web.Request], Awaitable[dict[str, Any]]]


class Service:
    """The HTTP front of every direction's service."""

    def __init__(self, directions: dict[str, DirectionService]) -> None:
        self.directions = directions
        self.runner: web.AppRunner | None = None
        self.port = 0

    def app(self) -> web.Application:
        app = web.Application(client_max_size=1 << 20)
        app.router.add_get("/health", self._health)
        app.router.add_get("/d/{direction}/status", self._route(self._status))
        app.router.add_post("/d/{direction}/check", self._route(self._check))
        app.router.add_post("/d/{direction}/calibrate", self._route(self._calibrate))
        app.router.add_get("/d/{direction}/jobs/{job}", self._route(self._job))
        return app

    def _route(self, handler: Handler) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def route(request: web.Request) -> web.Response:
            service = self.directions.get(request.match_info["direction"])
            given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if service is None or not secrets.compare_digest(given, service.token):
                return web.json_response({"error": "unknown direction or bad token"}, status=403)
            try:
                return web.json_response(await handler(service, request))
            except (ValueError, KeyError) as exc:
                return web.json_response({"error": str(exc).strip("'\"")}, status=400)
        return route

    @staticmethod
    async def _health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    @staticmethod
    async def _status(service: DirectionService, _request: web.Request) -> dict[str, Any]:
        return service.status()

    @staticmethod
    async def _check(service: DirectionService, request: web.Request) -> dict[str, Any]:
        return await service.check((await request.json()).get("task"))

    @staticmethod
    async def _calibrate(service: DirectionService, request: web.Request) -> dict[str, Any]:
        return await service.calibrate((await request.json()).get("task"))

    @staticmethod
    async def _job(service: DirectionService, request: web.Request) -> dict[str, Any]:
        return service.job(request.match_info["job"])

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self.runner = web.AppRunner(self.app(), access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, host, port)
        await site.start()
        sockets = getattr(site._server, "sockets", None) or []  # noqa: SLF001 - the bound port
        self.port = sockets[0].getsockname()[1] if sockets else port
        return self.port

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()


def cal_report(lay: DirectionLayout, name: str, k: int) -> dict[str, Any] | None:
    path = lay.round(name, k) / "cal" / CALIBRATION
    return read_json(path) if path.is_file() else None
