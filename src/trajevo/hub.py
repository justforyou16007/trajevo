"""``trajevo data``: the feedback's directions, each in its own environment, until each has its
calibrated tasks; then the export.

```
<run_root>/iter-NNN/
  data.json                  the feedback used, the directions run, how each ended
  directions/<d>/            per direction (see trajevo.service): work/ (materials/, tasks/,
                             reports/), rounds/, state.json, session/ (the session logs)
  export/
    sft.jsonl                trainable segments of passed, clean attempts of accepted tasks
    rollouts.jsonl           every graded calibration attempt (main segment), with its score
    tasks/<d>-<task>/        accepted tasks in the Harbor layout (harbor run -p)
    stats.json, summary.json
```

A direction runs one long agent session (``prompts/direction.md``): it collects material,
writes tasks, has them checked and calibrated through ``trajevo-env`` and reworks them from the
reports, until ``hub.tasks_per_direction`` tasks are accepted. The session runs on this machine
(``agents.cli``) or, with ``hub.env_command``, wherever the execution side starts it (e.g. a
container, skills/exec-env). Containers for attempts are only ever started by this process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from trajevo.accept import _Collector, OUTCOME
from trajevo.agent import memory_problems, minimal_env, render_template, run_process, run_session
from trajevo.calibrate import ACCEPTED, Calibrator, Limits
from trajevo.config import CliTemplate, Config, ConfigError
from trajevo.directions import Direction, direction_problems, parse_directions, select
from trajevo.fsutil import read_json, write_json, write_jsonl
from trajevo.generate import load_spec
from trajevo.harbor import export_task
from trajevo.judging import Agents
from trajevo.leakage import LeakageIndex, index_for, text_problem
from trajevo.service import DirectionLayout, DirectionService, Service, cal_report
from trajevo.trajectory import INFRA_ERROR, MAIN, analyse

log = logging.getLogger(__name__)

ENV_CLI = Path(__file__).resolve().parents[2] / "skills" / "exec-env" / "scripts" / "trajevo_env.py"


class Hub:
    def __init__(self, config: Config, iteration: int, feedback: Path | None = None,
                 only: list[str] | None = None) -> None:
        if iteration < 1:
            raise ConfigError("iterations start at 1")
        self.config, self.iteration = config, iteration
        self.root = config.run_root / f"iter-{iteration:03d}"
        feedback = feedback or config.feedback
        if feedback is None or not feedback.is_file():
            raise ConfigError("trajevo data needs a feedback.md (--feedback, config feedback, or run trajevo feedback)")
        self.feedback: Path = feedback
        self.only = only
        self.agents = Agents(config, self.root / "logs")
        self._index: LeakageIndex | None = None

    def index(self) -> LeakageIndex:
        if self._index is None:
            self._index = index_for(self.config.leakage, self.config.require_benchmark_texts())
        return self._index

    def directions(self) -> list[Direction]:
        text = self.feedback.read_text(encoding="utf-8", errors="replace")
        problem = text_problem(text, self.index(), self.config.leakage)
        if problem:
            raise ConfigError(f"feedback.md is {problem}: describe the failures, do not quote the tasks")
        directions = parse_directions(text)
        if not directions:
            raise ConfigError("feedback.md has no '### 方向 N：…' section (see the feedback skill)")
        problems = direction_problems(directions)
        if problems:
            raise ConfigError("; ".join(problems))
        return select(directions, self.only)

    def lay(self, direction: Direction) -> DirectionLayout:
        return DirectionLayout(self.root / "directions" / direction.id)

    async def run(self) -> dict[str, Any]:
        directions = self.directions()
        c = self.config
        if not c.executor.solve_command:
            raise ConfigError("executor.solve_command is needed: calibration runs each task's reference solution")
        if not c.hub.env_command and not c.hub.local_session:
            raise ConfigError("hub.env_command is not set: direction sessions would run on this machine without "
                              "isolation (they could edit calibration state). Configure skills/exec-env, or set "
                              "hub.local_session: true for trusted runs")
        self.root.mkdir(parents=True, exist_ok=True)
        limits = {"containers": asyncio.Semaphore(c.hub.max_containers),
                  "judges": asyncio.Semaphore(c.pipeline.concurrency.judge)}
        services: dict[str, DirectionService] = {}
        for d in directions:
            lay = self.lay(d)
            for sub in (lay.materials, lay.tasks, lay.reports, lay.session):
                sub.mkdir(parents=True, exist_ok=True)
            if c.sandbox_check and not c.hub.env_command:
                problems = memory_problems(lay.work, "the direction's work dir")
                if problems:
                    raise ConfigError(problems[0])
            calibrator = Calibrator(c, self.agents, Limits(asyncio.Semaphore(c.calibrate.parallel),
                                                           limits["containers"], limits["judges"]))
            services[d.id] = DirectionService(c, d, lay, calibrator, self.index)
        service = Service(services)
        port = await service.start(c.hub.bind_host)
        record: dict[str, Any] = {"iteration": self.iteration, "feedback": str(self.feedback),
                                  "directions": {d.id: d.title for d in directions}, "port": port, "ended": {}}
        write_json(self.root / "data.json", record)
        slots = asyncio.Semaphore(c.hub.directions_in_parallel)

        async def one(d: Direction) -> None:
            async with slots:
                record["ended"][d.id] = await self.run_direction(d, services[d.id], port)
                write_json(self.root / "data.json", record)

        try:
            await asyncio.gather(*(one(d) for d in directions))
        finally:
            await service.stop()
        record["export"] = await asyncio.to_thread(self.export, directions)
        write_json(self.root / "data.json", record)
        return record

    async def run_direction(self, d: Direction, service: DirectionService, port: int) -> dict[str, Any]:
        """Sessions until the target is met (or the time / restarts are used up), then wait for
        the calibrations they started."""
        service.resume()
        deadline = time.monotonic() + self.config.hub.direction_timeout_s
        sessions = []
        for k in range(self.config.hub.session_restarts + 1):
            if service.n_accepted() >= self.config.hub.tasks_per_direction:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 60:
                break
            prompt = self.prompt(d, service, k)
            (service.lay.session / f"prompt-{k}.md").write_text(prompt, encoding="utf-8")
            started = time.time()
            try:
                result = await self.session(d, service, port, prompt, remaining, k)
            except Exception as exc:  # noqa: BLE001 - one direction failing must not stop the others
                log.exception("direction %s: session %d failed", d.id, k)
                result = {"error": f"{type(exc).__name__}: {exc}"}
            sessions.append({"session": k, "started": started, "ended": time.time(), **result})
            write_json(service.lay.session / "sessions.json", sessions)
            await service.wait_idle()
            if result.get("error") and k == 0 and not service.state["tasks"]:
                break
        await service.wait_idle()
        return {"accepted": service.n_accepted(), "sessions": len(sessions),
                "tasks": {n: t.get("status") for n, t in service.state["tasks"].items()}}

    def prompt(self, d: Direction, service: DirectionService, k: int) -> str:
        c = self.config
        path = c.prompts_dir / "direction.md"
        if not path.is_file():
            raise ConfigError(f"prompt {path} is missing")
        cli = "trajevo-env" if c.hub.env_command else f'"{sys.executable}" "{ENV_CLI}"'
        mode = {"single": "单轮", "multi": "多轮（带模拟用户）"}.get(d.mode or "", "未说明")
        yes = {True: "必须带", False: "不能带", None: "可带可不带"}
        lines = [path.read_text(encoding="utf-8").rstrip().replace("{env_cli}", cli), "", "---", "", "## 本次会话", "",
                 f"- direction: {d.id}（{d.title}）",
                 f"- task_type: {mode}；skills {yes[d.with_skills]}；MCP {yes[d.with_mcp]}",
                 f"- env_cli: {cli}",
                 f"- target_accepted: {c.hub.tasks_per_direction}",
                 f"- bootstrap_tasks: {c.hub.bootstrap_tasks}",
                 f"- max_rounds_per_task: {c.hub.max_rounds + 1}",
                 f"- max_tasks: {c.hub.max_tasks_per_direction}",
                 f"- calibration: 参考解 >= {c.calibrate.oracle_min}；空工作区 <= {c.calibrate.nop_max}；"
                 f"做题 {c.calibrate.attempts} 次的{'通过率' if c.calibrate.metric == 'pass_rate' else '平均得分'}在 "
                 f"[{c.calibrate.low}, {c.calibrate.high}]（通过 = 得分率 >= {c.grading.pass_ratio}）"]
        if c.generation.runtime.strip():
            lines.append(f"- runtime: {c.generation.runtime.strip()}")
        lines += ["", "## 方向说明（来自 feedback.md）", "", d.text]
        if k:
            status = json.dumps(service.status(), ensure_ascii=False, indent=1)
            lines += ["", "## 接着上一次会话继续", "",
                      "上一次会话已经结束，但目标还没达到。工作目录里的材料、题目和报告都还在；先看 "
                      f"`{cli} status` 和 reports/，再继续。当前状态：", "", "```json", status, "```"]
        return "\n".join(lines) + "\n"

    async def session(self, d: Direction, service: DirectionService, port: int, prompt: str, timeout_s: float,
                      k: int) -> dict[str, Any]:
        c = self.config
        model = c.harness.direction(c.model)
        if not c.hub.env_command:
            env = {"TRAJEVO_ENV_URL": f"http://127.0.0.1:{port}", "TRAJEVO_ENV_TOKEN": service.token,
                   "TRAJEVO_ENV_DIRECTION": d.id}
            return await run_session(c, "direction", prompt, service.lay.work, service.lay.session, timeout_s, env,
                                     model=model, settings_extra=c.harness.direction_settings, hint=f"{d.id}-{k}")
        prompt_file = service.lay.session / f"prompt-{k}.md"
        skills = [str(s) for s in c.agents.role("direction").skills]
        variables = {"python": sys.executable, **c.template_vars, "work": str(service.lay.work.resolve()),
                     "prompt": str(prompt_file.resolve()), "model": model, "service_port": str(port),
                     "token": service.token, "direction": d.id, "skills": json.dumps(skills),
                     "out": str((service.lay.session / f"s{k}").resolve())}
        invocation = render_template(CliTemplate(argv=c.hub.env_command, stdin=False), variables, None)
        result = await run_process(invocation, service.lay.session, timeout_s,
                                   service.lay.session / f"env-{k}.stdout.log", service.lay.session / f"env-{k}.stderr.log",
                                   minimal_env(c.hub.env_passthrough))
        return {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s}

    # --- export ------------------------------------------------------------------------------------
    def export(self, directions: list[Direction]) -> dict[str, Any]:
        out = self.root / "export"
        collector = _Collector(self.config, self.iteration)
        rollouts: list[dict[str, Any]] = []
        tasks_stats: list[dict[str, Any]] = []
        for d in directions:
            lay = self.lay(d)
            state = read_json(lay.state_file) if lay.state_file.exists() else {"tasks": {}}
            for name, task in sorted(state["tasks"].items()):
                rounds = [r for r in task.get("rounds", []) if r.get("verdict")]
                if not rounds:
                    continue
                last = rounds[-1]
                base = lay.round(name, last["round"])
                report = cal_report(lay, name, last["round"]) or {}
                outcomes = _attempt_outcomes(base / "cal" / "attempts")
                meta = {"direction": d.id, "task": name, "round": last["round"], "verdict": last["verdict"]}
                tasks_stats.append({**meta, "status": task.get("status"), "n_rounds": len(rounds),
                                    "rounds": [{k: r.get(k) for k in ("round", "verdict", "why", "pass_rate",
                                                                      "mean_ratio")} for r in rounds],
                                    "oracle": (report.get("oracle") or {}).get("ratio"),
                                    "nop": (report.get("nop") or {}).get("ratio"),
                                    "weak_items": report.get("weak_items", []),
                                    "real_files": sorted({m for u in last.get("materials") or [] for m in u.get("matched", [])})})
                for r in rounds:
                    rollouts += _rollouts(self.config, lay, name, r, meta)
                if task.get("status") == ACCEPTED and outcomes:
                    collector.add_task(base / "staged", outcomes, task_id=f"{d.id}-{name}", extra=meta)
                    export_task(base / "snapshot", base / "staged", out / "tasks" / f"{d.id}-{name}")
        write_jsonl(out / "sft.jsonl", collector.sft)
        write_jsonl(out / "rollouts.jsonl", rollouts)
        verdicts: dict[str, int] = {}
        for t in tasks_stats:
            verdicts[t["verdict"]] = verdicts.get(t["verdict"], 0) + 1
        stats = {"iteration": self.iteration, "calibrate": self.config.calibrate.model_dump(),
                 "directions": [{"id": d.id, "title": d.title, "mode": d.mode, "with_skills": d.with_skills,
                                 "with_mcp": d.with_mcp,
                                 "n_tasks": sum(t["direction"] == d.id for t in tasks_stats),
                                 "n_accepted": sum(t["direction"] == d.id and t["status"] == ACCEPTED
                                                   for t in tasks_stats)} for d in directions],
                 "tasks": tasks_stats}
        write_json(out / "stats.json", stats)
        summary = {"iteration": self.iteration, "n_directions": len(directions), "n_tasks": len(tasks_stats),
                   "n_accepted": sum(t["status"] == ACCEPTED for t in tasks_stats), "verdicts": verdicts,
                   "n_sft": len(collector.sft), "n_rollouts": len(rollouts), "dropped": collector.dropped}
        write_json(out / "summary.json", summary)
        return summary


def _attempt_outcomes(attempts: Path) -> list[tuple[Path, dict[str, Any]]]:
    out = []
    for attempt_dir in sorted(p for p in attempts.glob("*") if p.is_dir()):
        try:
            outcome = read_json(attempt_dir / OUTCOME)
        except (OSError, json.JSONDecodeError):
            continue
        if not outcome.get("superseded"):
            out.append((attempt_dir, outcome))
    return out


def _rollouts(config: Config, lay: DirectionLayout, name: str, r: dict[str, Any], meta: dict[str, Any]
              ) -> list[dict[str, Any]]:
    """The main conversation of every graded attempt of one round, with its score."""
    base = lay.round(name, r["round"])
    out = []
    for attempt_dir, outcome in _attempt_outcomes(base / "cal" / "attempts"):
        if outcome.get("status") == INFRA_ERROR or not outcome.get("graded"):
            continue
        try:
            report, segments = analyse(base / "staged", load_spec(base / "staged"), attempt_dir / "out", config.export)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        main = next((s for s in segments if s.kind == MAIN), None)
        if main is None:
            continue
        out.append({"messages": list(main.messages), "tools": list(main.tools) or None,
                    "meta": {**meta, "round": r["round"], "round_verdict": r.get("verdict"),
                             "attempt": attempt_dir.name, "ratio": outcome.get("ratio"),
                             "passed": outcome.get("passed"), "clean": report["clean"]}})
    return out
