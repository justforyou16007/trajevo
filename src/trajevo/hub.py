"""``trajevo data``: the feedback's scenarios, each in its own environment, until each has its
calibrated tasks; then the export.

```
<run_root>/
  data.json                  the feedback used, the scenarios run, how each ended
  scenarios/<s>/            per scenario (see trajevo.service): work/ (materials/, tasks/,
                             reports/), rounds/, state.json, session/ (the session logs)
  export/
    sft.jsonl                trainable segments of passed, clean attempts of accepted tasks
    rollouts.jsonl           every graded calibration attempt (main segment), with its score
    tasks/<s>-<task>/        accepted Harbor-layout tasks (TrajEvo dialogue/runtime adapter)
    stats.json, summary.json
```

A scenario runs one long agent session (``prompts/author.md``): it collects material,
writes tasks, has them checked and calibrated through ``trajevo-env`` and reworks them from the
reports, until the configured trajectory/task goal or budget is reached. The session runs on this machine
(``agents.cli``) or, with ``hub.env_command``, wherever the execution side starts it (e.g. a
container, skills/exec-env). Containers for attempts are only ever started by this process.
"""

from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any

from trajevo.accept import _Collector, OUTCOME, attempt_outcomes
from trajevo.agent import memory_problems, host_env, render_template, run_process, run_session
from trajevo.calibrate import ACCEPTED, Calibrator, Limits
from trajevo.config import CliTemplate, Config, ConfigError
from trajevo.scenarios import Scenario, feedback_problems, parse_scenarios, select
from trajevo.fsutil import file_digest, read_json, write_json, write_jsonl
from trajevo.tasks import load_spec
from trajevo.harbor import export_task
from trajevo.leakage import LeakageIndex, index_for
from trajevo.service import ScenarioLayout, ScenarioService, Service, cal_report
from trajevo.trajectory import INFRA_ERROR, MAIN, analyse
from trajevo.targets import balanced_sft, scenario_targets

log = logging.getLogger(__name__)

ENV_CLI = Path(__file__).resolve().parents[2] / "skills" / "exec-env" / "scripts" / "trajevo_env.py"


def check_run_root(root: Path, resume: bool) -> dict[str, Any] | None:
    """Allow prepared inputs, but require explicit resume for generation state."""
    marker = root / "data.json"
    if marker.exists():
        if not resume:
            raise ConfigError(f"{root} already contains a run: use --resume or a new run_root")
        try:
            record = read_json(marker)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot resume: {marker} is not a valid run record") from exc
        if not isinstance(record, dict) or not record.get("feedback_sha256") or not isinstance(record.get("scenarios"), dict):
            raise ConfigError(f"cannot resume: {marker} is not a valid run record")
        return record
    if resume:
        raise ConfigError(f"cannot resume: {marker} does not exist")
    if (root / "export").exists() or any((root / "scenarios").glob("*/state.json")) or any(
            (root / "scenarios").glob("*/rounds")):
        raise ConfigError(f"{root} contains generation state without data.json: use a new run_root")
    return None


class Hub:
    def __init__(self, config: Config, *, feedback: Path | None = None,
                 only: list[str] | None = None, resume: bool = False) -> None:
        self.config = config
        self.root = config.run_root
        self.resume = resume
        feedback = feedback or config.feedback
        if feedback is None or not feedback.is_file():
            raise ConfigError("trajevo data needs a feedback.md (--feedback, config feedback, or run trajevo feedback)")
        self.feedback: Path = feedback
        self.only = only
        self._index: LeakageIndex | None = None

    def index(self) -> LeakageIndex:
        if self._index is None:
            self._index = index_for(self.config.leakage, self.config.require_benchmark_texts())
        return self._index

    def scenarios(self) -> list[Scenario]:
        try:
            text = self.feedback.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ConfigError("feedback.md must be valid UTF-8") from exc
        scenarios = parse_scenarios(text)
        if not scenarios:
            raise ConfigError("feedback.md has no '### 场景 N：…' section (see the feedback skill)")
        problems = feedback_problems(text, self.config.leakage.benchmark_labels)
        if problems:
            raise ConfigError("; ".join(problems))
        return select(scenarios, self.only)

    def lay(self, scenario: Scenario) -> ScenarioLayout:
        return ScenarioLayout(self.root / "scenarios" / scenario.id)

    async def run(self) -> dict[str, Any]:
        previous = check_run_root(self.root, self.resume)
        scenarios = self.scenarios()
        feedback_hash = file_digest(self.feedback)
        selected = {d.id: d.title for d in scenarios}
        if previous is not None and (previous["feedback_sha256"] != feedback_hash or previous["scenarios"] != selected):
            raise ConfigError("cannot resume with changed feedback or scenario selection: use a new run_root")
        c = self.config
        if not c.execution.runtime_command and not c.execution.local_verifier:
            raise ConfigError("executor.backend: docker is required for isolated verification; local_verifier is for trusted tests")
        if not c.hub.env_command and not c.hub.local_session:
            raise ConfigError("executor.backend: docker is required for isolated author sessions; "
                              "hub.local_session: true allows trusted local runs")
        self.index()  # fail before paid authoring if the final-task reference corpus is unavailable
        self.root.mkdir(parents=True, exist_ok=True)
        limits = {"containers": asyncio.Semaphore(c.hub.max_containers),
                  "judges": asyncio.Semaphore(c.execution.verify_parallel)}
        services: dict[str, ScenarioService] = {}
        expectations = scenario_targets([d.id for d in scenarios], c.hub.target_trajectories)
        for d in scenarios:
            lay = self.lay(d)
            for sub in (lay.materials, lay.tasks, lay.reports, lay.session):
                sub.mkdir(parents=True, exist_ok=True)
            if c.sandbox_check and not c.hub.env_command:
                problems = memory_problems(lay.work, "the scenario's work dir")
                if problems:
                    raise ConfigError(problems[0])
            calibrator = Calibrator(c, Limits(asyncio.Semaphore(c.calibrate.parallel),
                                                           limits["containers"], limits["judges"]))
            services[d.id] = ScenarioService(c, d, lay, calibrator, self.index,
                                             lambda: sum(s.n_trajectories() for s in services.values()),
                                             expected_trajectories=expectations[d.id])
        service = Service(services)
        port = await service.start(c.hub.bind_host)
        record: dict[str, Any] = {"run_root": str(self.root), "feedback": str(self.feedback),
                                  "feedback_sha256": feedback_hash,
                                  "scenarios": selected, "expected_trajectories": expectations, "port": port, "ended": {}}
        write_json(self.root / "data.json", record)
        slots = asyncio.Semaphore(c.hub.scenarios_in_parallel)

        async def one(d: Scenario) -> None:
            async with slots:
                record["ended"][d.id] = await self.run_scenario(d, services[d.id], port)
                write_json(self.root / "data.json", record)

        try:
            await asyncio.gather(*(one(d) for d in scenarios))
        finally:
            await service.stop()
        record["export"] = await asyncio.to_thread(self.export, scenarios)
        write_json(self.root / "data.json", record)
        return record

    async def run_scenario(self, d: Scenario, service: ScenarioService, port: int) -> dict[str, Any]:
        """Sessions until the target is met (or the time / restarts are used up), then wait for
        the calibrations they started."""
        service.resume()
        deadline = time.monotonic() + self.config.hub.scenario_timeout_s
        sessions = []
        for k in range(self.config.hub.session_restarts + 1):
            if service.target_reached() or service.expected_reached():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 60:
                break
            prompt = self.prompt(d, service, k)
            (service.lay.session / f"prompt-{k}.md").write_text(prompt, encoding="utf-8")
            started = time.time()
            try:
                result = await self.session(d, service, port, prompt, remaining, k)
            except Exception as exc:  # noqa: BLE001 - one scenario failing must not stop the others
                log.exception("scenario %s: session %d failed", d.id, k)
                result = {"error": f"{type(exc).__name__}: {exc}"}
            sessions.append({"session": k, "started": started, "ended": time.time(), **result})
            write_json(service.lay.session / "sessions.json", sessions)
            await service.wait_idle()
            if result.get("error") and k == 0 and not service.state["tasks"]:
                break
        await service.wait_idle()
        return {"accepted": service.n_accepted(), "n_trajectories": service.n_trajectories(), "sessions": len(sessions),
                "tasks": {n: t.get("status") for n, t in service.state["tasks"].items()}}

    def prompt(self, d: Scenario, service: ScenarioService, k: int) -> str:
        c = self.config
        path = c.prompts_dir / "author.md"
        if not path.is_file():
            raise ConfigError(f"prompt {path} is missing")
        cli = "trajevo-env" if c.hub.env_command else f'"{sys.executable}" "{ENV_CLI}"'
        mode = {"single": "单轮", "multi": "多轮（带模拟用户）"}.get(d.mode or "", "未说明")
        yes = {True: "必须带", False: "不能带", None: "可带可不带"}
        lines = [path.read_text(encoding="utf-8").rstrip().replace("{env_cli}", cli), "", "---", "", "## 本次会话", "",
                 f"- scenario: {d.id}（{d.title}）",
                 f"- task_type: {mode}；skills {yes[d.with_skills]}；MCP {yes[d.with_mcp]}",
                 f"- env_cli: {cli}",
                 f"- target_trajectories: {c.hub.target_trajectories}",
                 f"- global_trajectories: {service.total_trajectories()}",
                 f"- expected_trajectories: {service.expected_trajectories}",
                 f"- scenario_trajectories: {service.n_trajectories()}",
                 f"- bootstrap_tasks: {c.hub.bootstrap_tasks}",
                 f"- max_rounds_per_task: {c.hub.max_rounds + 1}",
                 f"- max_tasks: {c.hub.max_tasks_per_scenario}",
                  f"- calibration: 参考解必须通过任务 verifier；空做仅作诊断；做题 {c.calibrate.attempts} 次的严格通过率"
                  f"在 [{c.calibrate.low}, {c.calibrate.high}] 内。"]
        if c.runtime.strip():
            lines.append(f"- runtime: {c.runtime.strip()}")
        if c.hub.target_trajectories is not None:
            lines += ["- 本场景预计产出约 expected_trajectories 条合格 SFT；查看 status 的 n_trajectories 和 remaining_expected_trajectories。",
                      "- 接近本场景预期后结束会话，为其他场景保留预算。预期是软目标，不为凑数量降低质量或复制相似任务。",
                      "- 全局 target_reached 为 true 或题目、修订、时间预算耗尽时停止。一次求解可能形成多条训练记录。"]
        else:
            lines.append(f"- target_accepted: {c.hub.tasks_per_scenario}")
        lines += ["", "## 业务场景（来自 feedback.md）", "", d.text]
        if k:
            status = json.dumps(service.status(), ensure_ascii=False, indent=1)
            lines += ["", "## 接着上一次会话继续", "",
                      "上一次会话已经结束，但目标还没达到。工作目录里的材料、题目和报告都还在；先看 "
                      f"`{cli} status` 和 reports/，再继续。当前状态：", "", "```json", status, "```"]
        return "\n".join(lines) + "\n"

    async def session(self, d: Scenario, service: ScenarioService, port: int, prompt: str, timeout_s: float,
                      k: int) -> dict[str, Any]:
        c = self.config
        model = c.harness.author(c.model)
        if not c.hub.env_command:
            env = {"TRAJEVO_ENV_URL": f"http://127.0.0.1:{port}", "TRAJEVO_ENV_TOKEN": service.token,
                   "TRAJEVO_ENV_SCENARIO": d.id}
            return await run_session(c, "author", prompt, service.lay.work, service.lay.session, timeout_s, env,
                                     model=model, settings_extra=c.harness.author_settings, hint=f"{d.id}-{k}")
        prompt_file = service.lay.session / f"prompt-{k}.md"
        skills = [str(s) for s in c.agents.role("author").skills]
        variables = {"python": sys.executable, **c.template_vars, "work": str(service.lay.work.resolve()),
                     "prompt": str(prompt_file.resolve()), "model": model, "service_port": str(port),
                     "token": service.token, "scenario": d.id, "skills": json.dumps(skills),
                     "out": str((service.lay.session / f"s{k}").resolve())}
        invocation = render_template(CliTemplate(argv=c.hub.env_command, stdin=False), variables, None)
        result = await run_process(invocation, service.lay.session, timeout_s,
                                   service.lay.session / f"env-{k}.stdout.log", service.lay.session / f"env-{k}.stderr.log",
                                   host_env(c, c.hub.env_passthrough))
        return {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s}

    # --- export ------------------------------------------------------------------------------------
    def export(self, scenarios: list[Scenario]) -> dict[str, Any]:
        out = self.root / "export"
        collector = _Collector(self.config)
        rollouts: list[dict[str, Any]] = []
        tasks_stats: list[dict[str, Any]] = []
        for d in scenarios:
            lay = self.lay(d)
            state = read_json(lay.state_file) if lay.state_file.exists() else {"tasks": {}}
            for name, task in sorted(state["tasks"].items()):
                rounds = [r for r in task.get("rounds", []) if r.get("verdict")]
                if not rounds:
                    continue
                last = rounds[-1]
                base = lay.round(name, last["round"])
                report = cal_report(lay, name, last["round"]) or {}
                outcomes = attempt_outcomes(base / "cal" / "attempts")
                meta = {"scenario": d.id, "task": name, "round": last["round"], "verdict": last["verdict"]}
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
                    collector.add_task(base / "snapshot", outcomes, task_id=f"{d.id}-{name}", extra=meta)
                    export_task(base / "snapshot", out / "tasks" / f"{d.id}-{name}")
        available = len(collector.sft)
        available_by_scene = Counter(r['meta']['scenario'] for r in collector.sft)
        target = self.config.hub.target_trajectories
        if target is not None:
            collector.sft = balanced_sft(collector.sft, target)
            if available > target:
                collector.dropped["over_target"] = available - target
        write_jsonl(out / "sft.jsonl", collector.sft)
        write_jsonl(out / "rollouts.jsonl", rollouts)
        if self.config.export.pairs:
            write_jsonl(out / "pairs.jsonl", collector.pairs)
        verdicts: dict[str, int] = {}
        for t in tasks_stats:
            verdicts[t["verdict"]] = verdicts.get(t["verdict"], 0) + 1
        expectations = scenario_targets([d.id for d in scenarios], target)
        exported_by_scene = Counter(r['meta']['scenario'] for r in collector.sft)
        distribution = [{"id": d.id, "title": d.title, "expected_trajectories": expectations[d.id],
                         "available_trajectories": available_by_scene[d.id], "n_sft": exported_by_scene[d.id],
                         "remaining_trajectories": max(0, expectations[d.id] - exported_by_scene[d.id])
                                                   if expectations[d.id] is not None else None,
                         "over_expected": max(0, exported_by_scene[d.id] - expectations[d.id])
                                           if expectations[d.id] is not None else None} for d in scenarios]
        stats = {"calibrate": self.config.calibrate.model_dump(),
                 "scenarios": [{"id": d.id, "title": d.title, "mode": d.mode, "with_skills": d.with_skills,
                                 **distribution[i],
                                 "with_mcp": d.with_mcp,
                                 "n_tasks": sum(t["scenario"] == d.id for t in tasks_stats),
                                 "n_accepted": sum(t["scenario"] == d.id and t["status"] == ACCEPTED
                                                   for t in tasks_stats)} for i, d in enumerate(scenarios)],
                 "tasks": tasks_stats}
        write_json(out / "stats.json", stats)
        summary = {"n_scenarios": len(scenarios), "n_tasks": len(tasks_stats),
                   "n_accepted": sum(t["status"] == ACCEPTED for t in tasks_stats), "verdicts": verdicts,
                    "n_sft": len(collector.sft), "n_rollouts": len(rollouts),
                     "target_trajectories": target, "available_trajectories": available,
                     "target_reached": len(collector.sft) >= target if target is not None else None,
                     "remaining_trajectories": max(0, target - len(collector.sft)) if target is not None else None,
                    "n_pairs": len(collector.pairs), "dropped": collector.dropped}
        summary['scenarios'] = distribution
        summary['scenario_expectations_reached'] = (all(s['remaining_trajectories'] == 0 for s in distribution)
                                                     if target is not None else None)
        write_json(out / "summary.json", summary)
        return summary


def _rollouts(config: Config, lay: ScenarioLayout, name: str, r: dict[str, Any], meta: dict[str, Any]
              ) -> list[dict[str, Any]]:
    """The main conversation of every graded attempt of one round, with its score."""
    base = lay.round(name, r["round"])
    out = []
    for attempt_dir, outcome in attempt_outcomes(base / "cal" / "attempts"):
        if outcome.get("status") == INFRA_ERROR or not outcome.get("graded"):
            continue
        try:
            report, segments = analyse(base / "snapshot", load_spec(base / "snapshot"), attempt_dir / "out", config.export)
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
