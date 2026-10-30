"""Calibration: is a task worth training on? Three checks, all graded by the same judges:

- **oracle**: the reference solution (``solution/solve.sh``) run in the task's runtime must
  reach ``calibrate.oracle_min`` — otherwise the rubric or the solution is wrong;
- **nop**: the untouched workspace must stay at or below ``calibrate.nop_max`` — otherwise the
  rubric rewards doing nothing;
- **solver**: ``calibrate.attempts`` real attempts (the solve model, through the executor and
  the recording gateway); their pass rate (or mean score) must lie in [low, high].

Verdicts: ``accepted``, ``too_easy``, ``too_hard``, ``oracle_failed``, ``nop_nonzero``,
``broken`` (the task could not be run or graded). A report for the task's author lists the
scores, the judges' reasons per rubric item and where the attempts failed.

```
<work>/<task>/cal-<round>/
  oracle/{out/, grades/, outcome.json}
  nop/{out/, grades/, outcome.json}
  attempts/<a>/{exec.json, out/, trace.json, transcript.md, grades/, outcome.json}
  calibration.json
```
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.accept import OUTCOME
from trajevo.agent import minimal_env, render_template, run_process
from trajevo.config import CliTemplate, Config
from trajevo.fsutil import copy_tree, read_json, write_json
from trajevo.generate import MCP, WORKSPACE, load_spec
from trajevo.harbor import SOLUTION, SOLUTION_TRANSCRIPT
from trajevo.judging import Agents, grade_reasons, judge
from trajevo.trajectory import INFRA_ERROR, OK, analyse, execute, render_transcript

log = logging.getLogger(__name__)

ACCEPTED, TOO_EASY, TOO_HARD = "accepted", "too_easy", "too_hard"
ORACLE_FAILED, NOP_NONZERO, BROKEN = "oracle_failed", "nop_nonzero", "broken"
CALIBRATION = "calibration.json"


@dataclass
class Limits:
    """Concurrency of one direction: its own executions, every direction's, and judges."""

    direction: asyncio.Semaphore
    containers: asyncio.Semaphore
    judges: asyncio.Semaphore


def verdict(config: Config, oracle: float | None, nop: float | None, ratios: list[float],
            passed: list[bool]) -> tuple[str, str]:
    """(verdict, why) from the three checks' scores."""
    c = config.calibrate
    if oracle is None or nop is None:
        return BROKEN, "the reference solution or the empty workspace could not be graded"
    if oracle < c.oracle_min:
        return ORACLE_FAILED, f"the reference solution scored {oracle:.2f} (needs >= {c.oracle_min})"
    if nop > c.nop_max:
        return NOP_NONZERO, f"the untouched workspace scored {nop:.2f} (must be <= {c.nop_max})"
    if not ratios:
        return BROKEN, "no solver attempt could be graded"
    if c.metric == "pass_rate":
        value = sum(passed) / len(passed)
        label = f"pass rate {sum(passed)}/{len(passed)}"
    else:
        value = sum(ratios) / len(ratios)
        label = f"mean score {value:.2f}"
        spread = statistics.pstdev(ratios) if len(ratios) > 1 else 0.0
        if c.low <= value <= c.high and spread < c.std_min:  # every attempt alike: all pass or none does
            return TOO_EASY if value >= config.grading.pass_ratio else TOO_HARD, \
                f"{label}, but every attempt scores alike (std {spread:.2f} < {c.std_min})"
    if value > c.high:
        return TOO_EASY, f"{label} is above {c.high}"
    if value < c.low:
        return TOO_HARD, f"{label} is below {c.low}"
    return ACCEPTED, f"{label} lies in [{c.low}, {c.high}]"


class IncompleteRound(RuntimeError):
    """Some check could not be run or graded (serving, judges): no verdict without the evidence."""


async def _all(*aws: Any) -> list[Any]:
    """Like gather, but every awaitable has finished before an exception propagates (a failed
    round must not leave siblings writing into a directory the next round reuses)."""
    results = await asyncio.gather(*aws, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return list(results)


class Calibrator:
    """Calibrates staged tasks (internal layout + solution/) of one direction."""

    def __init__(self, config: Config, agents: Agents, limits: Limits) -> None:
        self.config, self.agents, self.limits = config, agents, limits

    async def _solve(self, handoff_dir: Path, solution: Path, out: Path) -> dict[str, Any]:
        """The reference solution through executor.solve_command (the execution side)."""
        variables = {"python": sys.executable, **self.config.template_vars, "handoff": str(handoff_dir.resolve()),
                     "out": str(out.resolve()), "solution": str(solution.resolve())}
        invocation = render_template(CliTemplate(argv=self.config.executor.solve_command, stdin=False), variables, None)
        out.mkdir(parents=True, exist_ok=True)
        result = await run_process(invocation, out.parent, self.config.executor.timeout_s,
                                   out.parent / "solve.stdout.log", out.parent / "solve.stderr.log",
                                   minimal_env(self.config.executor.env_passthrough))
        return {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s}

    async def oracle(self, task_dir: Path, handoff_dir: Path, run_dir: Path) -> dict[str, Any]:
        cached = _cached(run_dir)
        if cached is not None:
            return cached
        async with self.limits.direction, self.limits.containers:
            process = await self._solve(handoff_dir, task_dir / SOLUTION, run_dir / "out")
        transcript = run_dir / "transcript.md"
        given = task_dir / SOLUTION_TRANSCRIPT
        log_text = (run_dir / "out" / "solve.log").read_text(encoding="utf-8", errors="replace") \
            if (run_dir / "out" / "solve.log").is_file() else ""
        transcript.write_text("# Reference solution\n\n" + (given.read_text(encoding="utf-8") if given.is_file() else
                              "(the reference solution ran as a script; judge the final workspace)") +
                              f"\n\n## solve.sh output\n\n```\n{log_text[-4000:]}\n```\n", encoding="utf-8")
        if not (run_dir / "out" / WORKSPACE).is_dir():
            outcome = {"graded": False, "ratio": None, "process": process, "no_workspace": True,
                       "problems": ["solve.sh produced no workspace (see solve.log)"]}
        else:
            outcome = {**await judge(self.config, self.agents, self.limits.judges, task_dir, run_dir, transcript),
                       "process": process}
        write_json(run_dir / OUTCOME, outcome)
        return outcome

    async def nop(self, task_dir: Path, run_dir: Path) -> dict[str, Any]:
        cached = _cached(run_dir)
        if cached is not None:
            return cached
        copy_tree(task_dir / WORKSPACE, run_dir / "out" / WORKSPACE)
        if (task_dir / MCP).is_dir():
            copy_tree(task_dir / MCP, run_dir / "out" / "mcp_state")
        transcript = run_dir / "transcript.md"
        transcript.write_text("# Rollout transcript\n\n(the agent did nothing: no reply, no tool call)\n",
                              encoding="utf-8")
        outcome = await judge(self.config, self.agents, self.limits.judges, task_dir, run_dir, transcript)
        write_json(run_dir / OUTCOME, outcome)
        return outcome

    async def attempt(self, task_dir: Path, handoff_dir: Path, handoff_id: str, attempts_dir: Path,
                      k: int) -> dict[str, Any]:
        """One solver attempt with infra retries (``a<k>``, ``a<k>-r<r>``)."""
        outcome: dict[str, Any] = {}
        for r in range(self.config.pipeline.infra_retries + 1):
            name = f"a{k}" if r == 0 else f"a{k}-r{r}"
            attempt_dir = attempts_dir / name
            cached = _cached(attempt_dir)
            if cached is not None and not cached.get("superseded"):
                return cached
            if cached is not None:
                continue
            if (attempt_dir / "trace.json").exists():
                report = read_json(attempt_dir / "trace.json")
            else:
                async with self.limits.direction, self.limits.containers:
                    process = await execute(self.config, handoff_dir, handoff_id, attempt_dir, name,
                                            model=self.config.harness.solve(self.config.model))
                report, segments = await asyncio.to_thread(analyse, task_dir, load_spec(task_dir),
                                                           attempt_dir / "out", self.config.export, process)
                (attempt_dir / "transcript.md").write_text(render_transcript(segments), encoding="utf-8")
                write_json(attempt_dir / "trace.json", report)
            if report["status"] == INFRA_ERROR and r < self.config.pipeline.infra_retries:
                write_json(attempt_dir / OUTCOME, {"attempt": name, "status": INFRA_ERROR,
                                                   "reason": report["reason"], "superseded": True})
                continue
            outcome = {"attempt": name, "status": report["status"], "clean": report["clean"],
                       "passed": False, "ratio": 0.0, "issues": report["issues"][:5]}
            if report["status"] == OK:
                outcome.update(await judge(self.config, self.agents, self.limits.judges, task_dir, attempt_dir))
            else:
                outcome["reason"] = report["reason"]
            write_json(attempt_dir / OUTCOME, outcome)
            return outcome
        return outcome

    async def calibrate(self, task_dir: Path, handoff_dir: Path, handoff_id: str, cal_dir: Path,
                        attempts: int | None = None) -> dict[str, Any]:
        """All three checks of one round; the oracle and nop gates run first, the solver
        attempts only when both pass. Writes and returns ``calibration.json``. A check that
        could not be run or graded (infrastructure failures that used up their retries, judges
        that failed) raises ``IncompleteRound``: the verdict needs every attempt."""
        if (cal_dir / CALIBRATION).exists():
            return read_json(cal_dir / CALIBRATION)
        cal_dir.mkdir(parents=True, exist_ok=True)
        oracle, nop = await _all(self.oracle(task_dir, handoff_dir, cal_dir / "oracle"),
                                 self.nop(task_dir, cal_dir / "nop"))
        if not nop.get("graded"):
            raise IncompleteRound(f"the untouched workspace could not be graded: {nop.get('problems')}")
        oracle_ratio = oracle.get("ratio") if oracle.get("graded") else None
        nop_ratio = nop.get("ratio")
        if oracle_ratio is None and oracle.get("no_workspace"):
            oracle_ratio = 0.0  # solve.sh ran but left nothing to grade: the author's problem (oracle_failed)
        if oracle_ratio is None:
            raise IncompleteRound(f"the reference solution could not be run or graded: {oracle.get('problems')}")
        outcomes: list[dict[str, Any]] = []
        gates_ok = oracle_ratio >= self.config.calibrate.oracle_min and nop_ratio <= self.config.calibrate.nop_max
        if gates_ok:
            n = attempts or self.config.calibrate.attempts
            outcomes = await _all(*(self.attempt(task_dir, handoff_dir, handoff_id, cal_dir / "attempts", k)
                                    for k in range(n)))
            missing = [o for o in outcomes if o.get("status") == INFRA_ERROR
                       or (o.get("status") == OK and not o.get("graded"))]
            if missing:
                raise IncompleteRound(f"{len(missing)} of {n} solver attempts could not be run or graded: "
                                      + "; ".join(str(o.get("reason") or o.get("problems")) for o in missing)[:400])
        graded = [o for o in outcomes if o.get("status") == OK]
        failed = [o for o in outcomes if o.get("status") != OK]  # timeouts, agent errors: failures of the agent
        ratios = [float(o["ratio"]) for o in graded] + [0.0 for _ in failed]
        passed = [bool(o.get("passed")) for o in graded] + [False for _ in failed]
        result_verdict, why = verdict(self.config, oracle_ratio, nop_ratio, ratios, passed)
        report = {
            "verdict": result_verdict, "why": why,
            "oracle": {"ratio": oracle_ratio, "scores": oracle.get("scores"), "problems": oracle.get("problems"),
                       "reasons": grade_reasons(cal_dir / "oracle"), "process": oracle.get("process")},
            "nop": {"ratio": nop_ratio, "scores": nop.get("scores"), "reasons": grade_reasons(cal_dir / "nop")},
            "attempts": [{k: o.get(k) for k in ("attempt", "status", "clean", "passed", "ratio", "scores",
                                                "weak_items", "reason", "issues")} for o in outcomes],
            "pass_rate": round(sum(passed) / len(passed), 4) if passed else None,
            "mean_ratio": round(sum(ratios) / len(ratios), 4) if ratios else None,
            "weak_items": _weak(outcomes),
            "item_reasons": {o["attempt"]: grade_reasons(cal_dir / "attempts" / o["attempt"])
                             for o in outcomes if o.get("attempt")},
        }
        write_json(cal_dir / CALIBRATION, report)
        return report


def _cached(run_dir: Path) -> dict[str, Any] | None:
    """A finished check (graded, or superseded by an infra retry); a failed judge runs again."""
    path = run_dir / OUTCOME
    if not path.exists():
        return None
    outcome = read_json(path)
    if outcome.get("superseded") or outcome.get("graded") is not False:
        return outcome
    if (run_dir / "grades").exists():
        shutil.rmtree(run_dir / "grades")
    path.unlink()
    return None


def _weak(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for o in outcomes:
        for item in o.get("weak_items") or []:
            counts[item] = counts.get(item, 0) + 1
    return [{"id": k, "n_attempts": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]
