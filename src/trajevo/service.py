"""The host side of the scenario environments: what ``trajevo-env`` talks to.

A scenario environment (one long agent session) collects material and writes tasks in its
work dir; it asks this service to **check** a task and to **calibrate** it. The service never
lets the session touch containers: it snapshots the task, converts it to the internal format,
runs every check, hands it to the execution side and grades the attempts (``calibrate``),
then writes a report back into the work dir for the author to act on.

HTTP on 127.0.0.1 (a container reaches it through ``host.docker.internal``), one bearer token
per scenario, every route below ``/s/<scenario>/``:

```
GET  status                  targets, every task's rounds and verdicts, running jobs
POST check      {"task"}     the task's problems (nothing is kept)
POST calibrate  {"task"}     {"job", "round"} or {"problems"}; one round at a time per task
GET  jobs/<job>              {"state": "running"|"done"|"failed", "verdict", "why", "report"}
```

```
<run_root>/scenarios/<s>/
  work/                       the session's work dir (materials/, tasks/, reports/)
  rounds/<task>/r<k>/{snapshot/, snapshot/, handoff/, cal/}   what was calibrated, exactly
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
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from aiohttp import web

from trajevo.agent import fill, host_env
from trajevo.calibrate import ACCEPTED, CALIBRATION, Calibrator, IncompleteRound
from trajevo.config import Config
from trajevo.scenarios import Scenario
from trajevo.accept import count_task_trajectories
from trajevo.fsutil import FILE, copy_tree, is_link, read_json, remove_tree, walk_tree, write_json
from trajevo.tasks import DOCKERFILE, check_env, handoff, material_usage, mcp_smoke, type_problems, usage_problems
from trajevo.harbor import TASK_NAME, layout_problems, material_uses, source_problems
from trajevo.leakage import LeakageIndex, check_task
from trajevo.inputs import MANIFEST, check_materials

log = logging.getLogger(__name__)

RUNNING, DONE, FAILED = "running", "done", "failed"


@dataclass(frozen=True)
class ScenarioLayout:
    root: Path  # <run_root>/scenarios/<s>

    work = property(lambda self: self.root / "work")
    materials = property(lambda self: self.root / "work" / "materials")
    tasks = property(lambda self: self.root / "work" / "tasks")
    reports = property(lambda self: self.root / "work" / "reports")
    state_file = property(lambda self: self.root / "state.json")
    session = property(lambda self: self.root / "session")

    def round(self, task: str, k: int) -> Path:
        return self.root / "rounds" / task / f"r{k}"


class ScenarioService:
    """One scenario: its tasks, rounds and calibration jobs."""

    def __init__(self, config: Config, scenario: Scenario, lay: ScenarioLayout, calibrator: Calibrator,
                 index: Callable[[], LeakageIndex], trajectory_total: Callable[[], int] | None = None,
                 expected_trajectories: int | None = None) -> None:
        self.config, self.scenario, self.lay, self.calibrator = config, scenario, lay, calibrator
        self.index = index
        self.trajectory_total = trajectory_total
        self.expected_trajectories = expected_trajectories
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

    def n_trajectories(self) -> int:
        return sum(t.get("n_sft", 0) for t in self.state["tasks"].values() if t.get("status") == ACCEPTED)

    def total_trajectories(self) -> int:
        return self.trajectory_total() if self.trajectory_total else self.n_trajectories()

    def target_reached(self) -> bool:
        target = self.config.hub.target_trajectories
        return self.total_trajectories() >= target if target is not None else self.n_accepted() >= self.config.hub.tasks_per_scenario

    def expected_reached(self) -> bool:
        return (self.expected_trajectories is not None and self.expected_trajectories > 0
                and self.n_trajectories() >= self.expected_trajectories)

    def status(self) -> dict[str, Any]:
        hub = self.config.hub
        return {
            "scenario": self.scenario.id, "title": self.scenario.title,
            "target_accepted": hub.tasks_per_scenario if hub.target_trajectories is None else None,
            "accepted": self.n_accepted(),
            "target_trajectories": hub.target_trajectories, "n_trajectories": self.n_trajectories(),
            "expected_trajectories": self.expected_trajectories,
            "remaining_expected_trajectories": max(0, self.expected_trajectories - self.n_trajectories())
                                               if self.expected_trajectories is not None else None,
            "global_trajectories": self.total_trajectories(), "target_reached": self.target_reached(),
            "remaining_trajectories": max(0, hub.target_trajectories - self.total_trajectories())
                                      if hub.target_trajectories is not None else None,
            "max_tasks": hub.max_tasks_per_scenario, "max_rounds_per_task": hub.max_rounds + 1,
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
        """MCP servers are the author's code: with ``execution.runtime_command`` they are tried
        in the task's runtime (offline, its container), not on this machine."""
        command = self.config.execution.runtime_command
        if not command:
            return None
        dockerfile = staged / DOCKERFILE

        def runner(root: Path, argv: list[str]) -> int:
            variables = {"python": sys.executable, **self.config.template_vars, "dir": str(root),
                         "dockerfile": str(dockerfile) if dockerfile.is_file() else ""}
            full = [fill(arg, variables) for arg in command] + ["--environment", str(staged / "environment"), "--", *argv]
            try:
                result = subprocess.run(full, cwd=root, env=host_env(self.config, self.config.executor.env_passthrough),
                                        capture_output=True, timeout=900)
                (root / "runtime.stderr.log").write_bytes(result.stderr or b"")
                return result.returncode
            except subprocess.TimeoutExpired:
                return 124

        return runner

    def check_dir(self, task: Path, name: str) -> tuple[list[str], list[dict[str, Any]]]:
        """Every check of a task (Harbor layout ``task``), checking the immutable native task."""
        links = [rel for rel, _, kind in walk_tree(task) if kind != FILE]
        if is_link(task) or links:
            return [f"the task may only hold regular files and directories (links: {links[:5] or [task.name]})"], []
        problems = layout_problems(task, name)
        if problems:
            return problems, []
        staged = task
        problems = check_env(staged, self.config.agents.harness_files)
        if problems:
            return problems, []
        problems = type_problems(staged, self.scenario.task_type())
        uses = material_uses(task)
        if uses:
            problems += check_materials(self.lay.materials)
        problems += source_problems(task, self.lay.materials)
        if problems:
            return problems, []
        usage = material_usage(staged, self.lay.materials, uses)
        problems += usage_problems(usage)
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
        if any(is_link(p) for p in (self.lay.work, self.lay.tasks)) or any(kind != FILE for _, _, kind in walk_tree(path)):
            raise ValueError("task inputs must not contain links or special files")
        return name

    @asynccontextmanager
    async def _checked_snapshot(self, name: str):
        root = self.lay.root / "checks" / secrets.token_hex(8)
        task = root / name
        try:
            await asyncio.to_thread(copy_tree, self.lay.tasks / name, task)
            problems, usage = await asyncio.to_thread(self.check_dir, task, name)
            if not problems:
                async with self.calibrator.limits.scenario, self.calibrator.limits.containers:
                    problems = await asyncio.to_thread(mcp_smoke, task, runner=self._smoke_runner(task))
            yield task, problems, usage
        finally:
            await asyncio.to_thread(remove_tree, root)

    async def check(self, raw: Any) -> dict[str, Any]:
        name = self._name(raw)
        async with self._checked_snapshot(name) as (_, problems, usage):
            return {"task": name, "ok": not problems, "problems": problems, "materials": usage}

    # --- calibration ------------------------------------------------------------------------------
    async def calibrate(self, raw: Any) -> dict[str, Any]:
        name = self._name(raw)
        async with self._checked_snapshot(name) as (task, problems, usage):
            if problems:
                return {"task": name, "problems": problems}
            hub = self.config.hub
            async with self._lock:
                running = next((j for j, rec in self.jobs.items() if rec["task"] == name and rec["state"] == RUNNING), None)
                if running:
                    return {"task": name, "job": running, "round": self.jobs[running]["round"], "already_running": True}
                if hub.target_trajectories is not None and self.target_reached():
                    return {"task": name, "problems": ["global trajectory target reached; no new calibration needed"]}
                state = self.task_state(name)
                if state.get("status") == "rejected":
                    return {"task": name, "problems": ["task budget exhausted; write a new task"]}
                if state.get("status") == ACCEPTED:
                    return {"task": name, "problems": ["this task is accepted already; write a new task instead"]}
                if len(state["rounds"]) > hub.max_rounds:
                    return {"task": name, "problems": [f"this task used its {hub.max_rounds + 1} calibration rounds; "
                                                       "write a new task instead"]}
                started = [n for n, t in self.state["tasks"].items() if t.get("submissions")]
                if name not in started and len(started) >= hub.max_tasks_per_scenario:
                    return {"task": name, "problems": [f"this scenario calibrated {len(started)} tasks already (at most "
                                                       f"{hub.max_tasks_per_scenario})"]}
                k = len(state["rounds"])
                base = self.lay.round(name, k)
                digest = hashlib.sha256()
                for rel, path, kind in sorted(walk_tree(task), key=lambda item: item[0]):
                    if kind == FILE:
                        name_bytes, content = rel.encode(), path.read_bytes()
                        digest.update(len(name_bytes).to_bytes(8, "big"))
                        digest.update(name_bytes)
                        digest.update(len(content).to_bytes(8, "big"))
                        digest.update(content)
                signature = digest.hexdigest()
                if state.get("pending_digest") != signature or not (base / "snapshot").is_dir():
                    await asyncio.to_thread(remove_tree, base)
                    await asyncio.to_thread(copy_tree, task, base / "snapshot")
                state["pending_digest"] = signature
                job = f"{name}-r{k}-{secrets.token_hex(3)}"
                state["rounds"].append({"round": k, "job": job, "verdict": None, "materials": usage})
                state["submissions"] = state.get("submissions", 0) + 1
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
                elif (self.lay.round(name, r["round"]) / "snapshot").is_dir():
                    self._start(r["job"], name, r["round"])

    def handoff_id(self, name: str, k: int) -> str:
        return hashlib.sha256(f"{self.lay.root.resolve()}|{name}|{k}".encode()).hexdigest()[:16]

    async def _run(self, job: str, name: str, k: int) -> None:
        base = self.lay.round(name, k)
        try:
            if not (base / "handoff" / "handoff.json").is_file():
                await asyncio.to_thread(handoff, base / "snapshot", base / "handoff", self.handoff_id(name, k))
            report = await self.calibrator.calibrate(base / "snapshot", base / "handoff", self.handoff_id(name, k),
                                                     base / "cal")
            n_sft = await asyncio.to_thread(count_task_trajectories, self.config, base / "snapshot", base / "cal/attempts") \
                if report["verdict"] == ACCEPTED else 0
            await asyncio.to_thread(self._author_report, name, k, report)
            async with self._lock:
                state = self.task_state(name)
                state["n_sft"] = n_sft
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
                state["failures"] = state.get("failures", 0) + 1
                state["status"] = "rejected" if state["failures"] > self.config.execution.infra_retries else "open"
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


def render_report(name: str, k: int, report: dict[str, Any], criteria: dict[str, Any], config: Config) -> str:
    lines = [f"# Calibration of {name}, round {k}: {report['verdict']}", "", report.get("why", ""), "",
             "## Reference solution", json.dumps(report["oracle"], ensure_ascii=False, indent=2), "",
             "## Untouched workspace (diagnostic only)", json.dumps(report["nop"], ensure_ascii=False, indent=2), "",
             "## Solver attempts", "| attempt | status | score | passed | transcript |",
             "|---|---|---|---|---|"]
    for attempt in report.get("attempts", []):
        lines.append(f"| {attempt['attempt']} | {attempt['status']} | {attempt['ratio']} | {attempt['passed']} | "
                     f"r{k}/{attempt['attempt']}.transcript.md |")
    lines += ["", "## Verifier checks", "```json", json.dumps(report.get("item_reasons", {}), ensure_ascii=False, indent=2), "```", ""]
    return "\n".join(lines)


# --- HTTP -------------------------------------------------------------------------------------------


Handler = Callable[[ScenarioService, web.Request], Awaitable[dict[str, Any]]]


class Service:
    """The HTTP front of every scenario's service."""

    def __init__(self, scenarios: dict[str, ScenarioService]) -> None:
        self.scenarios = scenarios
        self.runner: web.AppRunner | None = None
        self.port = 0

    def app(self) -> web.Application:
        app = web.Application(client_max_size=1 << 20)
        app.router.add_get("/health", self._health)
        app.router.add_get("/s/{scenario}/status", self._route(self._status))
        app.router.add_post("/s/{scenario}/check", self._route(self._check))
        app.router.add_post("/s/{scenario}/calibrate", self._route(self._calibrate))
        app.router.add_get("/s/{scenario}/jobs/{job}", self._route(self._job))
        return app

    def _route(self, handler: Handler) -> Callable[[web.Request], Awaitable[web.Response]]:
        async def route(request: web.Request) -> web.Response:
            service = self.scenarios.get(request.match_info["scenario"])
            given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            if service is None or not secrets.compare_digest(given, service.token):
                return web.json_response({"error": "unknown scenario or bad token"}, status=403)
            try:
                return web.json_response(await handler(service, request))
            except (ValueError, KeyError) as exc:
                return web.json_response({"error": str(exc).strip("'\"")}, status=400)
        return route

    @staticmethod
    async def _health(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    @staticmethod
    async def _status(service: ScenarioService, _request: web.Request) -> dict[str, Any]:
        return service.status()

    @staticmethod
    async def _check(service: ScenarioService, request: web.Request) -> dict[str, Any]:
        return await service.check((await request.json()).get("task"))

    @staticmethod
    async def _calibrate(service: ScenarioService, request: web.Request) -> dict[str, Any]:
        return await service.calibrate((await request.json()).get("task"))

    @staticmethod
    async def _job(service: ScenarioService, request: web.Request) -> dict[str, Any]:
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


def cal_report(lay: ScenarioLayout, name: str, k: int) -> dict[str, Any] | None:
    path = lay.round(name, k) / "cal" / CALIBRATION
    return read_json(path) if path.is_file() else None
