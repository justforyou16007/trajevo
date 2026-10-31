"""Reference verification, diagnostic baseline, strict solver calibration and evidence."""
from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.accept import OUTCOME
from trajevo.agent import host_env, render_template, run_process
from trajevo.config import CliTemplate, Config
from trajevo.fsutil import copy_tree, read_json, write_json, remove_tree
from trajevo.tasks import MCP, WORKSPACE, load_spec
SOLUTION, SOLUTION_TRANSCRIPT = "solution", "solution/transcript.md"
from trajevo.verify import verify
from trajevo.trajectory import INFRA_ERROR, OK, analyse, execute, render_transcript

log = logging.getLogger(__name__)

ACCEPTED, TOO_EASY, TOO_HARD = "accepted", "too_easy", "too_hard"
NO_SUCCESS = 'no_success'
ORACLE_FAILED, BROKEN = "oracle_failed", "broken"
CALIBRATION = "calibration.json"


@dataclass
class Limits:
    """Concurrency of one scenario: its own executions, every scenario's, and judges."""

    scenario: asyncio.Semaphore
    containers: asyncio.Semaphore
    judges: asyncio.Semaphore


def verdict(config: Config, oracle: bool | None, nop: float | None, ratios: list[float],
            passed: list[bool]) -> tuple[str, str]:
    if oracle is None:
        return BROKEN, "the reference solution could not be verified"
    if not oracle:
        return ORACLE_FAILED, "the reference solution did not pass the task verifier"
    if not passed:
        return BROKEN, "no solver attempt could be verified"
    value = sum(passed) / len(passed)
    why = f"pass rate {sum(passed)}/{len(passed)}"
    if config.calibrate.high is not None and value > config.calibrate.high:
        return TOO_EASY, why + " is above the target range"
    if config.calibrate.low is not None and value < config.calibrate.low:
        return TOO_HARD, why + " is below the target range"
    if not any(passed):
        return NO_SUCCESS, 'no solver attempt passed; inspect the evidence before revising or sampling again'
    return ACCEPTED, why + " meets the configured acceptance policy"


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
    """Calibrates immutable native Harbor tasks of one scenario."""

    def __init__(self, config: Config, limits: Limits) -> None:
        self.config, self.limits = config, limits

    async def verify(self, task: Path, attempt: Path) -> dict[str, Any]:
        async with self.limits.judges, self.limits.scenario, self.limits.containers:
            return await verify(self.config, task, attempt)

    async def _solve(self, handoff_dir: Path, solution: Path, out: Path) -> dict[str, Any]:
        """The reference solution through executor.solve_command (the execution side)."""
        variables = {"python": sys.executable, **self.config.template_vars, "handoff": str(handoff_dir.resolve()),
                     "out": str(out.resolve()), "solution": str(solution.resolve())}
        invocation = render_template(CliTemplate(argv=self.config.executor.solve_command, stdin=False), variables, None)
        if out.exists() and not remove_tree(out):
            raise OSError(f"cannot clear reference output {out}")
        out.mkdir(parents=True, exist_ok=True)
        result = await run_process(invocation, out.parent, self.config.executor.timeout_s,
                                   out.parent / "solve.stdout.log", out.parent / "solve.stderr.log",
                                   host_env(self.config, self.config.executor.env_passthrough))
        return {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s}

    async def oracle(self, task_dir: Path, handoff_dir: Path, run_dir: Path) -> dict[str, Any]:
        cached = _cached(run_dir)
        if cached is not None:
            return cached
        if ((run_dir / "solve.process.json").is_file() and (run_dir / "out/workspace").is_dir()
                and (run_dir / "out/solve.result.json").is_file()
                and read_json(run_dir / "solve.process.json").get("returncode") == 0):
            process = read_json(run_dir / "solve.process.json")
        else:
            async with self.limits.scenario, self.limits.containers:
                process = await self._solve(handoff_dir, task_dir / SOLUTION, run_dir / "out")
            write_json(run_dir / "solve.process.json", process)
        transcript = run_dir / "transcript.md"
        given = task_dir / SOLUTION_TRANSCRIPT
        log_text = (run_dir / "out" / "solve.log").read_text(encoding="utf-8", errors="replace") \
            if (run_dir / "out" / "solve.log").is_file() else ""
        transcript.write_text("# Reference solution\n\n" + (given.read_text(encoding="utf-8") if given.is_file() else
                              "(the reference solution ran as a script; judge the final workspace)") +
                              f"\n\n## solve.sh output\n\n```\n{log_text[-4000:]}\n```\n", encoding="utf-8")
        script_result = run_dir / "out/solve.result.json"
        script = read_json(script_result) if script_result.is_file() else None
        if script is None or process["timed_out"] or (process["returncode"] != 0 and script.get("returncode") == 0):
            outcome = {"graded": False, "problems": ["reference wrapper failed without a complete script result"], "process": process}
        elif script.get("returncode") != 0:
            outcome = {"graded": True, "ratio": 0.0, "passed": False, "checks": [],
                       "problems": ["reference solution process failed; see oracle.solve.log"], "process": process}
        elif not (run_dir / "out" / "workspace").is_dir():
            outcome = {"graded": False, "ratio": None, "process": process, "no_workspace": True,
                       "problems": ["solve.sh produced no workspace (see solve.log)"]}
        else:
            outcome = {**await self.verify(task_dir, run_dir),
                       "process": process}
        write_json(run_dir / OUTCOME, outcome)
        return outcome

    async def nop(self, task_dir: Path, run_dir: Path) -> dict[str, Any]:
        cached = _cached(run_dir)
        if cached is not None:
            return cached
        if (task_dir / WORKSPACE).is_dir():
            copy_tree(task_dir / WORKSPACE, run_dir / "out" / "workspace")
        else:
            (run_dir / "out" / "workspace").mkdir(parents=True, exist_ok=True)
        if (task_dir / MCP).is_dir():
            copy_tree(task_dir / MCP, run_dir / "out" / "mcp_state")
        transcript = run_dir / "transcript.md"
        transcript.write_text("# Rollout transcript\n\n(the agent did nothing: no reply, no tool call)\n",
                              encoding="utf-8")
        outcome = await self.verify(task_dir, run_dir)
        write_json(run_dir / OUTCOME, outcome)
        return outcome

    async def attempt(self, task_dir: Path, handoff_dir: Path, handoff_id: str, attempts_dir: Path,
                      k: int) -> dict[str, Any]:
        """One solver attempt with infra retries (``a<k>``, ``a<k>-r<r>``)."""
        outcome: dict[str, Any] = {}
        for r in range(self.config.execution.infra_retries + 1):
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
                if (attempt_dir / "exec.json").is_file() and (attempt_dir / "out").is_dir():
                    process = read_json(attempt_dir / "exec.json")
                else:
                    async with self.limits.scenario, self.limits.containers:
                        process = await execute(self.config, handoff_dir, handoff_id, attempt_dir, name,
                                                model=self.config.harness.solve(self.config.model))
                report, segments = await asyncio.to_thread(analyse, task_dir, load_spec(task_dir),
                                                           attempt_dir / "out", self.config.export, process)
                (attempt_dir / "transcript.md").write_text(render_transcript(segments), encoding="utf-8")
                write_json(attempt_dir / "trace.json", report)
            if report["status"] == INFRA_ERROR and r < self.config.execution.infra_retries:
                write_json(attempt_dir / OUTCOME, {"attempt": name, "status": INFRA_ERROR,
                                                   "reason": report["reason"], "superseded": True})
                continue
            outcome = {"attempt": name, "status": report["status"], "clean": report["clean"],
                       "passed": False, "ratio": 0.0, "issues": report["issues"][:5]}
            if report["status"] == OK:
                outcome.update(await self.verify(task_dir, attempt_dir))
            else:
                outcome["reason"] = report["reason"]
            write_json(attempt_dir / OUTCOME, outcome)
            return outcome
        return outcome

    async def calibrate(self, task_dir: Path, handoff_dir: Path, handoff_id: str, cal_dir: Path,
                        attempts: int | None = None) -> dict[str, Any]:
        """Reference verification and an untouched diagnostic run first; solver
        attempts run only after the reference passes. Writes and returns ``calibration.json``. A check that
        could not be run or graded (infrastructure failures that used up their retries, judges
        that failed) raises ``IncompleteRound``: the verdict needs every attempt."""
        if (cal_dir / CALIBRATION).exists():
            return read_json(cal_dir / CALIBRATION)
        cal_dir.mkdir(parents=True, exist_ok=True)
        oracle, nop = await _all(self.oracle(task_dir, handoff_dir, cal_dir / "oracle"),
                                 self.nop(task_dir, cal_dir / "nop"))
        if not oracle.get("graded"):
            raise IncompleteRound(f"reference solution could not be run or verified: {oracle.get('problems')}")
        oracle_ratio = oracle.get("ratio")
        nop_ratio = nop.get("ratio")  # diagnostic only; refusal tasks can correctly preserve state
        outcomes: list[dict[str, Any]] = []
        gates_ok = bool(oracle.get("passed"))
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
        result_verdict, why = verdict(self.config, oracle.get("passed"), nop_ratio, ratios, passed)
        report = {
            "verdict": result_verdict, "why": why,
            "oracle": {"ratio": oracle_ratio, "passed": oracle.get("passed"), "scores": oracle.get("scores"), "problems": oracle.get("problems"),
                       "reasons": oracle.get("checks", []), "process": oracle.get("process")},
            "nop": {"ratio": nop_ratio, "passed": nop.get("passed"), "problems": nop.get("problems"), "scores": nop.get("scores"), "reasons": nop.get("checks", [])},
            "attempts": [{k: o.get(k) for k in ("attempt", "status", "clean", "passed", "ratio", "scores",
                                                "weak_items", "reason", "issues")} for o in outcomes],
            "pass_rate": round(sum(passed) / len(passed), 4) if passed else None,
            "mean_ratio": round(sum(ratios) / len(ratios), 4) if ratios else None,
            "weak_items": _weak(outcomes),
            "item_reasons": {o["attempt"]: o.get("checks", [])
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
    if outcome.get("status") == INFRA_ERROR and not outcome.get("superseded"):
        # A new bounded job can retry an infrastructure attempt that exhausted the last job.
        for leaf in (path, run_dir / "trace.json", run_dir / "exec.json"):
            leaf.unlink(missing_ok=True)
        return None
    if outcome.get("superseded") or outcome.get("graded") is not False:
        return outcome
    path.unlink()
    return None


def _weak(outcomes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for o in outcomes:
        for item in o.get("weak_items") or []:
            counts[item] = counts.get(item, 0) + 1
    return [{"id": k, "n_attempts": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])]
