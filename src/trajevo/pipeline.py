"""The main flow: generate data -> get trajectories -> accept, from a feedback.md and a
materials dir. Scenarios fan out into variants and variants into tasks; every task then runs its
own serial chain (build -> handoff -> k executions -> trace -> judges -> outcome) while all tasks
run concurrently, each kind of model call under its own limit (``pipeline.concurrency``). There is
no barrier between layers: a scenario's tasks start building as soon as it is refined. Work whose
output exists is skipped, so an interrupted run resumes where it stopped.

```
<run_root>/iter-NNN/
  inputs.json               the feedback / materials used and the materials excluded by leakage
  materials_index.jsonl     what the scenario and refine agents see of the materials
  scenarios.jsonl           layer 1 (ids added by code)
  variants/<scenario>.jsonl layer 2 (ids added by code)
  tasks/<task>/             layer 3: the built environments
  work/<task>/              build.json, leakage.json, handoff/, state.json,
                            attempts/<attempt>/{exec.json, out/, trace.json, transcript.md, grades/, outcome.json}
  logs/                     local agent sessions
  export/                   sft.jsonl, pairs.jsonl, stats.json, summary.json
```

``run_feedback`` and ``run_collect`` produce the two inputs on demand (skills do the work).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.accept import OUTCOME, check_grade, outcome_from_files, run_export
from trajevo.agent import fill, run_agent
from trajevo.config import STAGES, Config, ConfigError
from trajevo.fsutil import FILE, iter_jsonl, read_json, walk_tree, write_json, write_jsonl
from trajevo.generate import (
    DOCKERFILE,
    INSTRUCTION,
    MCP,
    RUBRIC,
    TASK_JSON,
    USER_SIM,
    WORKSPACE,
    check_env,
    check_scenarios,
    check_variants,
    handoff,
    MATERIAL_KINDS,
    SKILLS,
    load_spec,
    material_usage,
    mcp_smoke,
    usage_problems,
    scenario_ids,
    variant_ids,
)
from trajevo.leakage import LeakageIndex, check_task, index_for, screen_materials, text_problem
from trajevo.trajectory import INFRA_ERROR, OK, analyse, execute, render_transcript

log = logging.getLogger(__name__)

MANIFEST = "manifest.jsonl"
Check = Callable[[Path], list[str]]


@dataclass(frozen=True)
class Layout:
    root: Path

    @classmethod
    def of(cls, run_root: Path, iteration: int) -> Layout:
        return cls(run_root / f"iter-{iteration:03d}")

    inputs = property(lambda self: self.root / "inputs.json")
    materials_index = property(lambda self: self.root / "materials_index.jsonl")
    scenarios_file = property(lambda self: self.root / "scenarios.jsonl")
    tasks = property(lambda self: self.root / "tasks")
    logs = property(lambda self: self.root / "logs")
    export = property(lambda self: self.root / "export")

    def variants(self, scenario_id: str) -> Path:
        return self.root / "variants" / f"{scenario_id}.jsonl"

    def task(self, task_id: str) -> Path:
        return self.tasks / task_id

    def work(self, task_id: str) -> Path:
        return self.root / "work" / task_id

    def attempts(self, task_id: str) -> Path:
        return self.work(task_id) / "attempts"

    def scenarios(self) -> list[dict[str, Any]]:
        return list(iter_jsonl(self.scenarios_file))

    def items(self) -> list[dict[str, Any]]:
        """Every variant (= task) of the iteration, with its scenario's id and mode."""
        out = []
        for scenario in self.scenarios():
            out += list(iter_jsonl(self.variants(scenario["id"])))
        return out


# --- input screening and the materials index ------------------------------------------------------


def _manifest_rows(materials: Path) -> list[dict[str, Any]]:
    rows = []
    for manifest in sorted(materials.rglob(MANIFEST)):
        base = manifest.parent.relative_to(materials).as_posix()
        for row in iter_jsonl(manifest):
            if isinstance(row, dict) and row.get("file"):
                rel = f"{base}/{row['file']}" if base != "." else str(row["file"])
                rows.append({**row, "file": rel})
    return rows


def materials_index(materials: Path, excluded: set[str]) -> list[dict[str, Any]]:
    """manifest.jsonl rows (paths relative to the materials dir; files or directories), or every
    file if there is no manifest. Excluded entries, and directories holding one, are left out."""
    rows = _manifest_rows(materials) if materials.is_dir() else []
    if not rows and materials.is_dir():
        rows = [{"file": rel, "bytes": path.stat().st_size} for rel, path, kind in walk_tree(materials)
                if kind == FILE and not rel.endswith(MANIFEST)]

    def blocked(rel: str) -> bool:
        parts = rel.split("/")
        return (any("/".join(parts[:k]) in excluded for k in range(1, len(parts) + 1))
                or any(e.startswith(f"{rel}/") for e in excluded))

    return [r for r in rows if not blocked(r["file"]) and (materials / r["file"]).exists()]


def _quarantine(src: Path, quarantine: Path, flagged: dict[str, list[str]]) -> None:
    """Move flagged collected material out of a dir we produced and drop it from its manifest;
    the dropped rows go to the quarantine's manifest, so the material can be put back."""
    for rel in flagged:
        dst = quarantine / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src / rel), str(dst))
    write_json(quarantine / "flagged.json", flagged)
    manifest = src / MANIFEST
    if manifest.exists():
        rows = list(iter_jsonl(manifest))
        write_jsonl(manifest, [r for r in rows if str(r.get("file", "")) not in flagged])
        write_jsonl(quarantine / MANIFEST, [r for r in rows if str(r.get("file", "")) in flagged])


def check_materials(root: Path, max_reference_share: float = 1.0) -> list[str]:
    """manifest.jsonl lists existing files, each with a kind (data / document / code / media /
    reference) and a format; at most ``max_reference_share`` of them are reference-only."""
    manifest = root / MANIFEST
    if not manifest.is_file():
        return [f"materials/{MANIFEST} is missing"]
    try:
        rows = list(iter_jsonl(manifest))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"materials/{MANIFEST} is not JSON lines: {exc}"]
    if not rows:
        return [f"materials/{MANIFEST} lists nothing"]
    problems = []
    missing = [r.get("file") for r in rows if not isinstance(r, dict) or not (root / str(r.get("file", ""))).exists()]
    if missing:
        problems.append(f"materials/{MANIFEST} lists files that do not exist: {missing[:5]}")
    bad = [r.get("file") for r in rows if isinstance(r, dict) and
           (r.get("kind") not in MATERIAL_KINDS or not str(r.get("format", "")).strip())]
    if bad:
        problems.append(f"materials/{MANIFEST}: every row needs kind (one of {list(MATERIAL_KINDS)}) and format; "
                        f"missing or invalid for {bad[:5]}")
    reference = sum(isinstance(r, dict) and r.get("kind") == "reference" for r in rows)
    if reference > max_reference_share * len(rows):
        problems.append(f"materials/{MANIFEST}: {reference} of {len(rows)} entries are reference-only (at most "
                        f"{max_reference_share:.0%}): collect real data, documents, code or media files")
    return problems


# --- agents -------------------------------------------------------------------------------------------


class Agents:
    """Prompt files + retry-with-problems around ``run_agent``."""

    def __init__(self, config: Config, logs: Path) -> None:
        self.config, self.logs = config, logs

    def prompt(self, role: str, context: dict[str, Any], problems: list[str] | None = None) -> str:
        path = self.config.prompts_dir / f"{role}.md"
        if not path.is_file():
            raise ConfigError(f"prompt {path} is missing")
        lines = [path.read_text(encoding="utf-8").rstrip(), "", "---", "", "## 本次会话", ""]
        lines += [f"- {k}: {v}" for k, v in context.items()]
        if problems:
            lines += ["", "## 上一次的产出未通过检查，请修正后重新产出", "", *[f"- {p}" for p in problems]]
        return "\n".join(lines) + "\n"

    async def run(self, role: str, context: dict[str, Any], inputs: dict[str, Path], outputs: dict[str, Path],
                  check: Check | None = None, hint: str = "") -> dict[str, Any]:
        """Run ``role`` until its output passes ``check`` or the retries are used up."""
        problems: list[str] = []
        record: dict[str, Any] = {}
        for _ in range(self.config.pipeline.agent_retries + 1):
            record = await run_agent(self.config, role, self.prompt(role, context, problems), inputs, outputs,
                                     self.logs, check, hint=hint)
            if record["ok"]:
                break
            problems = record["problems"]
            log.info("%s %s: %s", role, hint, problems[:3])
        return record


def _with_ids(raw: Path, final: Path, ids: list[str], extra: dict[str, Any] | None = None
              ) -> list[dict[str, Any]]:
    """The agent's rows with code-assigned ids; the final file only appears once complete."""
    rows = [{**row, "id": i, **(extra or {})} for i, row in zip(ids, iter_jsonl(raw))]
    write_jsonl(final, rows)
    raw.unlink()
    return rows


def _quotas(n_scenarios: int, per_scenario: int, max_tasks: int) -> list[int]:
    """Variants per scenario: an even share of max_tasks, at most per_scenario each (with more
    scenarios than max_tasks, the first max_tasks scenarios get one each)."""
    if n_scenarios > max_tasks:
        return [1] * max_tasks + [0] * (n_scenarios - max_tasks)
    share = max(1, math.floor(max_tasks / max(1, n_scenarios)))
    quotas = [min(per_scenario, share)] * n_scenarios
    spare = max_tasks - sum(quotas)
    for k in range(n_scenarios):
        if spare <= 0:
            break
        extra = min(per_scenario - quotas[k], spare)
        quotas[k] += extra
        spare -= extra
    return quotas


# --- the pipeline ------------------------------------------------------------------------------------


class Pipeline:
    def __init__(self, config: Config, iteration: int, feedback: Path | None = None,
                 materials: Path | None = None) -> None:
        if iteration < 1:
            raise ConfigError("iterations start at 1")
        self.config, self.iteration = config, iteration
        self.lay = Layout.of(config.run_root, iteration)
        self.feedback = feedback or config.feedback
        self.materials = materials or config.materials_dir
        self.agents = Agents(config, self.lay.logs)
        conc = config.pipeline.concurrency
        self._refine = asyncio.Semaphore(conc.refine)
        self._build = asyncio.Semaphore(conc.build)
        self._execute = asyncio.Semaphore(conc.execute)
        self._judge = asyncio.Semaphore(conc.judge)
        self._index: LeakageIndex | None = None

    def index(self) -> LeakageIndex:
        if self._index is None:
            self._index = index_for(self.config.leakage, self.config.require_benchmark_texts())
        return self._index

    async def run(self, stages: tuple[str, ...] = STAGES) -> dict[str, Any]:
        unknown = set(stages) - set(STAGES)
        if unknown:
            raise ConfigError(f"unknown stages {sorted(unknown)}; choose from {STAGES}")
        self.lay.root.mkdir(parents=True, exist_ok=True)
        out: dict[str, Any] = {"iteration": self.iteration, "root": str(self.lay.root)}
        if "generate" in stages:
            out["inputs"] = await asyncio.to_thread(self.screen_inputs)
            out["scenarios"] = await self.scenarios()
        elif not self.lay.scenarios_file.exists():
            raise ConfigError(f"{self.lay.scenarios_file} does not exist: run the generate stage first")
        scenarios = self.lay.scenarios()
        quotas = _quotas(len(scenarios), self.config.generation.variants_per_scenario,
                         self.config.generation.max_tasks)
        states = await asyncio.gather(*(self.run_scenario(s, q, stages) for s, q in zip(scenarios, quotas)))
        out["tasks"] = [t for state in states for t in state]
        if "accept" in stages:
            out["export"] = await asyncio.to_thread(run_export, self.config, self.lay, self.iteration)
        return out

    # --- 1. generate ---------------------------------------------------------------------------------
    def screen_inputs(self) -> dict[str, Any]:
        """Check the inputs once per iteration; material matching benchmark texts is excluded."""
        if self.lay.inputs.exists():
            return read_json(self.lay.inputs)
        if self.feedback is None or not self.feedback.is_file():
            raise ConfigError("the main flow needs a feedback.md (--feedback or config feedback)")
        # feedback.md was written from raw results that hold the benchmark prompts
        problem = text_problem(self.feedback.read_text(encoding="utf-8", errors="replace"), self.index(),
                               self.config.leakage)
        if problem:
            raise ConfigError(f"feedback.md is {problem}: describe the failures, do not quote the tasks")
        excluded: dict[str, list[str]] = {}
        rows: list[dict[str, Any]] = []
        if self.materials is not None:
            if not self.materials.is_dir():
                raise ConfigError(f"materials dir {self.materials} does not exist")
            excluded = screen_materials(self.materials, self.index(), self.config.leakage)
            for row in materials_index(self.materials, set(excluded)):
                notes = json.dumps({k: v for k, v in row.items() if k != "file"}, ensure_ascii=False)
                if text_problem(notes, self.index(), self.config.leakage):
                    excluded[row["file"]] = ["its manifest entry is too similar to a benchmark task"]
                else:
                    rows.append(row)
        record = {"feedback": str(self.feedback), "materials": str(self.materials) if self.materials else None,
                  "excluded": excluded,
                  "allowed": {r["file"]: (r.get("kind") if r.get("kind") in MATERIAL_KINDS else "reference")
                              for r in rows}}
        write_jsonl(self.lay.materials_index, rows)
        write_json(self.lay.inputs, record)
        return {**record, "excluded": len(excluded), "allowed": len(rows)}

    def _runtime(self, context: dict[str, Any]) -> dict[str, Any]:
        """The execution environment the tasks will run in, when the deployment describes it."""
        runtime = self.config.generation.runtime.strip()
        return {**context, "runtime": runtime} if runtime else context

    def _inputs(self) -> dict[str, Path]:
        record = read_json(self.lay.inputs)
        return {"feedback.md": Path(record["feedback"]), "materials_index.jsonl": self.lay.materials_index}

    async def scenarios(self) -> dict[str, Any]:
        path = self.lay.scenarios_file
        if path.exists():
            return {"skipped": "scenarios exist"}
        limit = self.config.generation.max_scenarios
        raw = path.with_suffix(".raw.jsonl")
        record = await self.agents.run("scenarios", self._runtime({"iteration": self.iteration,
                                                                   "max_scenarios": limit}),
                                       self._inputs(), {"scenarios.jsonl": raw},
                                       lambda cwd: check_scenarios(cwd / "scenarios.jsonl", limit,
                                                                   self.config.generation.min_file_share))
        if not record["ok"]:
            raise RuntimeError(f"scenario generation failed: {record['problems']}")
        rows = _with_ids(raw, path, scenario_ids(list(iter_jsonl(raw))))
        return {"n_scenarios": len(rows)}

    async def refine(self, scenario: dict[str, Any], quota: int) -> list[dict[str, Any]]:
        path = self.lay.variants(scenario["id"])
        if path.exists():
            return list(iter_jsonl(path))
        inputs = read_json(self.lay.inputs)
        materials = Path(inputs.get("materials") or self.lay.root / "no-materials")
        allowed = inputs.get("allowed") or {}
        if isinstance(allowed, list):  # inputs screened before material kinds existed
            allowed = {rel: "reference" for rel in allowed}
        raw = path.with_suffix(".raw.jsonl")
        async with self._refine:
            context = self._runtime({"scenario": json.dumps(scenario, ensure_ascii=False), "max_variants": quota})
            record = await self.agents.run(
                "refine", context, self._inputs(), {"variants.jsonl": raw},
                lambda cwd: check_variants(cwd / "variants.jsonl", quota, materials, allowed,
                                           scenario.get("substrate", "tools")),
                hint=scenario["id"])
        if not record["ok"]:
            log.warning("scenario %s could not be refined: %s", scenario["id"], record["problems"][:3])
            return []
        ids = variant_ids(scenario["id"], list(iter_jsonl(raw)))
        return _with_ids(raw, path, ids, {"scenario_id": scenario["id"], "mode": scenario["mode"]})

    async def run_scenario(self, scenario: dict[str, Any], quota: int, stages: tuple[str, ...]
                           ) -> list[dict[str, Any]]:
        if quota < 1:
            return []
        if "generate" in stages:
            variants = await self.refine(scenario, quota)
        else:
            variants = list(iter_jsonl(self.lay.variants(scenario["id"])))
        return list(await asyncio.gather(*(self.run_task(scenario, v, stages) for v in variants)))

    def check_built(self, task_dir: Path, scenario: dict[str, Any], variant: dict[str, Any]) -> list[str]:
        """Code-assigned fields go into task.json first, then the format and leakage checks."""
        try:
            spec = read_json(task_dir / TASK_JSON)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return [f"{TASK_JSON} is missing or not JSON: {exc}"]
        if not isinstance(spec, dict):
            return [f"{TASK_JSON} must be an object"]
        write_json(task_dir / TASK_JSON, {**spec, "id": variant["id"], "scenario_id": scenario["id"],
                                          "variant_id": variant["id"]})
        problems = check_env(task_dir, self.config.agents.harness_files, expected_id=variant["id"])
        if problems:
            return problems
        if load_spec(task_dir).mode != scenario["mode"]:
            return [f"the scenario is {scenario['mode']}-turn, {TASK_JSON} says {spec.get('mode')}"]
        problems = self.type_problems(task_dir, scenario)
        problems += usage_problems(self.usage(task_dir, variant))
        if problems:
            return problems
        problems = mcp_smoke(task_dir)
        if problems:
            return problems
        return check_task(task_dir, self.index(), self.config.leakage)["reasons"]

    @staticmethod
    def type_problems(task_dir: Path, scenario: dict[str, Any]) -> list[str]:
        """The task is of the scenario's type: skills / MCP present exactly when asked for, and
        where its files come from is written down when it works on files."""
        problems = []
        has_skills = (task_dir / SKILLS).is_dir() and any((task_dir / SKILLS).iterdir())
        has_mcp = (task_dir / MCP).is_dir()
        for name, wanted, present in (("skills", scenario.get("with_skills"), has_skills),
                                      ("MCP tools", scenario.get("with_mcp"), has_mcp)):
            if wanted is True and not present:
                problems.append(f"the scenario's tasks come with {name}: create them for this task")
            if wanted is False and present:
                problems.append(f"the scenario's tasks come without {name}: remove them")
        if scenario.get("substrate") in ("files", "mixed") and not load_spec(task_dir).data_sources:
            problems.append(f"{TASK_JSON} needs data_sources: where each workspace file comes from "
                            '([{"file", "source", "license", "modified"}])')
        return problems

    def usage(self, task_dir: Path, variant: dict[str, Any]) -> list[dict[str, Any]]:
        materials = Path(read_json(self.lay.inputs).get("materials") or ".")
        return material_usage(task_dir, materials, variant.get("materials") or [])

    async def build(self, scenario: dict[str, Any], variant: dict[str, Any]) -> dict[str, Any]:
        task_id = variant["id"]
        record_path = self.lay.work(task_id) / "build.json"
        if record_path.exists():
            return read_json(record_path)
        materials = Path(read_json(self.lay.inputs).get("materials") or ".")
        inputs = {"feedback.md": self._inputs()["feedback.md"],
                  **{f"materials/{m['file']}": materials / m["file"] for m in variant.get("materials") or []}}
        context = {"scenario": json.dumps({k: v for k, v in scenario.items() if k != "id"}, ensure_ascii=False),
                   "variant": json.dumps({k: v for k, v in variant.items() if k not in ("id", "scenario_id")},
                                         ensure_ascii=False),
                   "mode": scenario["mode"], "output": "task/"}
        context = self._runtime(context)
        async with self._build:
            record = await self.agents.run("builder", context, inputs, {"task": self.lay.task(task_id)},
                                           lambda cwd: self.check_built(cwd / "task", scenario, variant),
                                           hint=task_id)
        result: dict[str, Any] = {"ok": record["ok"], "problems": record["problems"]}
        if record["ok"]:
            result["materials"] = await asyncio.to_thread(self.usage, self.lay.task(task_id), variant)
            leak = await asyncio.to_thread(check_task, self.lay.task(task_id), self.index(), self.config.leakage)
            write_json(self.lay.work(task_id) / "leakage.json", leak)
            await asyncio.to_thread(handoff, self.lay.task(task_id), self.lay.work(task_id) / "handoff",
                                    self.handoff_id(task_id))
        write_json(record_path, result)
        return result

    def handoff_id(self, task_id: str) -> str:
        """Opaque id for the execution side (the internal task id never leaves)."""
        return hashlib.sha256(f"{self.lay.root.resolve()}|{task_id}".encode()).hexdigest()[:16]

    async def run_task(self, scenario: dict[str, Any], variant: dict[str, Any], stages: tuple[str, ...]
                       ) -> dict[str, Any]:
        task_id = variant["id"]
        state: dict[str, Any] = {"id": task_id, "scenario_id": scenario["id"], "mode": scenario["mode"]}
        try:
            if "generate" in stages:
                build = await self.build(scenario, variant)
            else:
                path = self.lay.work(task_id) / "build.json"
                build = read_json(path) if path.exists() else {"ok": False, "problems": ["not built"]}
            state["built"] = build["ok"]
            if not build["ok"]:
                state["problems"] = build["problems"][:5]
            elif {"execute", "accept"} & set(stages):
                outcomes = await asyncio.gather(*(self.attempt_slot(task_id, k, stages)
                                                  for k in range(self.config.pipeline.attempts)))
                state["attempts"] = [{k: o.get(k) for k in ("attempt", "status", "passed", "ratio", "clean")}
                                     for o in outcomes]
                state["n_passed"] = sum(bool(o.get("passed")) for o in outcomes)
        except Exception as exc:  # noqa: BLE001 - one broken task must not stop the others
            log.exception("task %s failed", task_id)
            state.update(built=state.get("built", False), error=f"{type(exc).__name__}: {exc}")
        write_json(self.lay.work(task_id) / "state.json", state)
        return state

    # --- 2. get trajectories -------------------------------------------------------------------------
    async def attempt_slot(self, task_id: str, k: int, stages: tuple[str, ...]) -> dict[str, Any]:
        retries = self.config.pipeline.infra_retries
        result: dict[str, Any] = {}
        for r in range(retries + 1):
            attempt = f"a{k}" if r == 0 else f"a{k}-r{r}"
            attempt_dir = self.lay.attempts(task_id) / attempt
            report = await self.trace(task_id, attempt, attempt_dir, run="execute" in stages)
            if report is None:
                return {"attempt": attempt, "status": "pending"}
            if report["status"] == INFRA_ERROR and r < retries:
                write_json(attempt_dir / OUTCOME, {"attempt": attempt, "status": INFRA_ERROR,
                                                   "reason": report["reason"], "superseded": True})
                continue
            result = {"attempt": attempt, "status": report["status"], "clean": report["clean"]}
            if "accept" in stages:
                result = await self.accept(task_id, attempt, attempt_dir, report)
            return result
        return result

    async def trace(self, task_id: str, attempt: str, attempt_dir: Path, run: bool) -> dict[str, Any] | None:
        """The attempt's trace report: kept if written; analysed again from ``out/`` when only the
        report is missing (exec.json is written once the execution side has finished);
        otherwise the attempt is executed (with ``run``)."""
        if (attempt_dir / "trace.json").exists():
            return read_json(attempt_dir / "trace.json")
        task_dir = self.lay.task(task_id)
        if (attempt_dir / "exec.json").is_file() and (attempt_dir / "out").is_dir():
            process = read_json(attempt_dir / "exec.json")
        elif not run:
            return None
        else:
            async with self._execute:
                process = await execute(self.config, self.lay.work(task_id) / "handoff", self.handoff_id(task_id),
                                        attempt_dir, attempt)
        report, segments = await asyncio.to_thread(analyse, task_dir, load_spec(task_dir), attempt_dir / "out",
                                                   self.config.export, process)
        (attempt_dir / "transcript.md").write_text(render_transcript(segments), encoding="utf-8")
        write_json(attempt_dir / "trace.json", report)
        return report

    # --- 3. accept -----------------------------------------------------------------------------------
    async def accept(self, task_id: str, attempt: str, attempt_dir: Path, report: dict[str, Any]) -> dict[str, Any]:
        if (attempt_dir / OUTCOME).exists():
            previous = read_json(attempt_dir / OUTCOME)
            if previous.get("graded") is not False:  # judges that failed are tried again
                if previous.get("clean") != report["clean"]:  # the trace was analysed again
                    previous = {**previous, "clean": report["clean"]}
                    write_json(attempt_dir / OUTCOME, previous)
                return previous
        outcome: dict[str, Any] = {"attempt": attempt, "status": report["status"], "clean": report["clean"],
                                   "passed": False, "ratio": 0.0}
        if report["status"] == OK:
            outcome.update(await self.judge(self.lay.task(task_id), attempt_dir))
        else:
            outcome["reason"] = report["reason"]  # timeout or an infra failure that used up its retries
        write_json(attempt_dir / OUTCOME, outcome)
        return outcome

    async def judge(self, task_dir: Path, attempt_dir: Path) -> dict[str, Any]:
        grades_dir = attempt_dir / "grades"
        inputs = {name: task_dir / name for name in (TASK_JSON, INSTRUCTION, RUBRIC, USER_SIM)
                  if (task_dir / name).exists()}
        inputs.update({"transcript.md": attempt_dir / "transcript.md", "initial_workspace": task_dir / WORKSPACE})
        if (attempt_dir / "out" / WORKSPACE).is_dir():
            inputs[WORKSPACE] = attempt_dir / "out" / WORKSPACE
        if (task_dir / MCP).is_dir():
            inputs["initial_mcp"] = task_dir / MCP
            if (attempt_dir / "out" / "mcp_state").is_dir():
                inputs["final_mcp"] = attempt_dir / "out" / "mcp_state"
        if self.config.grading.runtime_command:
            if (task_dir / DOCKERFILE).is_file():
                inputs[DOCKERFILE] = task_dir / DOCKERFILE
            inputs[RUNTIME_WRAPPER] = write_runtime_wrapper(self.config, attempt_dir / RUNTIME_WRAPPER)

        async def one(j: int) -> dict[str, Any]:
            async with self._judge:
                return await self.agents.run("judge", {"attempt": attempt_dir.name}, inputs,
                                             {"grade.json": grades_dir / f"judge-{j}.json"},
                                             lambda cwd: check_grade(cwd / "grade.json", task_dir / RUBRIC),
                                             hint=f"{task_dir.name}-{attempt_dir.name}-{j}")

        if grades_dir.exists():
            shutil.rmtree(grades_dir)
        records = await asyncio.gather(*(one(j) for j in range(self.config.grading.n_judges)))
        failed = [p for r in records if not r["ok"] for p in r["problems"]]
        if failed:
            return {"graded": False, "problems": failed[:5]}
        result, problems = outcome_from_files(task_dir / RUBRIC, sorted(grades_dir.glob("judge-*.json")),
                                              self.config.grading.pass_ratio)
        if result is None:
            return {"graded": False, "problems": problems}
        return {"graded": True, "passed": result.passed, "ratio": result.ratio, "scores": result.scores,
                "weak_items": list(result.weak_items)}


RUNTIME_WRAPPER = "run_in_runtime.py"
_WRAPPER = '''"""Run a command in the task's runtime (the environment its Dockerfile describes, offline),
with this directory as the working directory:

    python run_in_runtime.py <command> [args...]
"""
import json
import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
dockerfile = here / "Dockerfile"
values = {{"{{dir}}": str(here), "{{dockerfile}}": str(dockerfile) if dockerfile.is_file() else ""}}
argv = json.loads({argv!r})
for key, value in values.items():
    argv = [arg.replace(key, value) for arg in argv]
if len(sys.argv) < 2:
    sys.exit(__doc__)
sys.exit(subprocess.run([*argv, "--", *sys.argv[1:]]).returncode)
'''


def write_runtime_wrapper(config: Config, path: Path) -> Path:
    """The judge's ``run_in_runtime.py``: grading.runtime_command with this machine's values
    filled in; ``{dir}`` / ``{dockerfile}`` are filled where the judge runs it."""
    variables = {"python": sys.executable, **config.template_vars, "dir": "{dir}", "dockerfile": "{dockerfile}"}
    argv = [fill(arg, variables) for arg in config.grading.runtime_command]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_WRAPPER.format(argv=json.dumps(argv)), encoding="utf-8")
    return path


# --- producing the inputs on demand ----------------------------------------------------------------


TASK_TEXTS = "task_texts"


TASK_TYPE_FIELDS = ("交互", "是否带 skills", "是否带 MCP", "数据")


def task_type_problems(feedback: str) -> list[str]:
    """Every environment direction states its task type: interaction, skills, MCP, data."""
    directions = len(re.findall(r"^#{2,4}\s*方向", feedback, re.M))
    problems = []
    for field in TASK_TYPE_FIELDS:
        found = len(re.findall(rf"{re.escape(field)}\s*[:：|]", feedback))
        if found < max(1, directions):
            problems.append(f"feedback.md: each environment direction needs its task type, '{field}' is given "
                            f"{found} time(s) for {max(1, directions)} direction(s) (see the feedback skill)")
    return problems


def check_feedback(cwd: Path, cfg: Config, with_texts: bool) -> list[str]:
    """feedback.md exists; with benchmark texts: they exist and feedback.md does not quote them."""
    text = (cwd / "feedback.md").read_text(encoding="utf-8", errors="replace") if (cwd / "feedback.md").is_file() else ""
    if not text.strip():
        return ["feedback.md is empty"]
    problems = task_type_problems(text)
    if problems or not with_texts:
        return problems
    texts = [p for p in (cwd / TASK_TEXTS).glob("*.txt") if p.read_text(encoding="utf-8", errors="replace").strip()]
    if not texts:
        return [f"{TASK_TEXTS}/ holds no benchmark task text (*.txt): write them with the task-texts skill"]
    problem = text_problem(text, index_for(cfg.leakage, cwd / TASK_TEXTS), cfg.leakage)
    return [f"feedback.md is {problem}: describe the capabilities and failure types, do not quote the tasks"] \
        if problem else []


async def run_feedback(config: Config, out: Path, results: Path | None = None, previous_stats: Path | None = None,
                       previous_feedback: Path | None = None, benchmarks: Path | None = None,
                       texts_out: Path | None = None) -> dict[str, Any]:
    """One agent with the feedback skill -> feedback.md. It works from evaluation results, from
    the benchmarks themselves (``benchmarks``: which benchmarks, where to find them; the agent
    fetches the tasks), and/or from the previous iteration's stats.json / feedback.md. With
    ``texts_out`` it also writes the benchmark task texts (one .txt per task) for the leakage
    check; feedback.md must not quote them."""
    named = {"results": results, "benchmarks.md": benchmarks, "stats.json": previous_stats,
             "previous_feedback.md": previous_feedback}
    inputs = {name: path for name, path in named.items() if path is not None}
    if not inputs:
        raise ConfigError("give evaluation results, a benchmarks description and/or the previous stats.json")
    missing = [str(p) for p in inputs.values() if not p.exists()]
    if missing:
        raise ConfigError(f"inputs do not exist: {missing}")
    lines = [f"按 feedback skill 的说明，阅读 {'、'.join(inputs)}，写出 feedback.md。"]
    if benchmarks is not None:
        lines.append("benchmarks.md 说明了目标测评：用 fetch-github / fetch-hf / fetch-arxiv 取回测评的题目、"
                     "环境和论文，分析它考察的能力和难点。")
    if texts_out is not None:
        lines.append(f"同时按 task-texts skill 的说明，把每道测评题的题面写成 {TASK_TEXTS}/<题目 id>.txt"
                     "（只要题面，不要答案和评分细则）。")
    lines.append("stats.json 是上一轮生成数据的统计，previous_feedback.md 是上一轮的反馈。")
    outputs = {"feedback.md": out, **({TASK_TEXTS: texts_out} if texts_out is not None else {})}
    return await run_agent(config, "feedback", "\n".join(lines) + "\n", inputs, outputs, out.parent / "logs",
                           lambda cwd: check_feedback(cwd, config, texts_out is not None))


async def run_collect(config: Config, feedback: Path, out: Path, n: int) -> dict[str, Any]:
    """``n`` agents with the collect / fetch-* skills in parallel -> out/c<k>/ (+ manifest.jsonl);
    material matching benchmark texts is moved to ``<out>.quarantine``."""
    index = index_for(config.leakage, config.require_benchmark_texts())

    async def one(k: int) -> dict[str, Any]:
        dest = out / f"c{k}"
        if dest.exists():
            return {"collector": dest.name, "skipped": True}
        staging = out.parent / f".{out.name}.staging" / dest.name
        prompt = (f"按 collect skill 的说明，围绕 feedback.md 采集材料，写到 materials/（含 manifest.jsonl）。"
                  f"你是第 {k + 1} 个采集者（共 {n} 个），按编号分工，避免与他人重复。\n")
        record = await run_agent(config, "collector", prompt, {"feedback.md": feedback}, {"materials": staging},
                                 out.parent / "logs", lambda cwd: check_materials(cwd / "materials", config.collect.max_reference_share),
                                 hint=dest.name)
        if not record["ok"]:
            return {"collector": dest.name, "ok": False, "problems": record["problems"]}
        flagged = await asyncio.to_thread(screen_materials, staging, index, config.leakage)
        await asyncio.to_thread(_quarantine, staging, out.parent / f"{out.name}.quarantine" / dest.name, flagged)
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(dest)
        return {"collector": dest.name, "ok": True, "quarantined": len(flagged)}

    results = await asyncio.gather(*(one(k) for k in range(n)))
    return {"collectors": list(results)}
