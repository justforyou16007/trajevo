#!/usr/bin/env python3
"""Judge one generated Ascend operator, from the files the agent delivered.

The judging itself is not ours. Two scripts of the upstream benchmark decide it, unmodified, and
what they decide is read from their exit codes rather than their output: their own authors note
that the output of a run can be polluted (several processes share the stream, and a line can come
back cut in half), which is why their verifier writes JSON to a file instead. An exit code cannot
be cut in half.

    eval/validate_ascendc_impl.py   does the implementation really use an AscendC kernel?
    measure.py                      does it compile, and does it compute what the reference does?

The degradation check is the benchmark's own, kept verbatim in `eval/` with its origin and licence
(`eval/upstream.json`, `eval/LICENSE.ascendopgensft`). The comparison is ours, following CANN Bench
(arXiv:2607.20518): a bound on the mean relative error and one ten times it on the largest. The
benchmark's own comparison is left unused because its thresholds were widened by ten to fifty times
what its documentation states, with nothing recorded about why.

The order matters. An implementation that quietly falls back to torch passes the numbers perfectly
and teaches a model to cheat, so it is refused before anything is measured.

Both run here. This environment is one the provider started for the judging alone, on a machine
with an accelerator, so nothing the agent installed while it worked can reach it — and the kernel
is built again from the sources it delivered, so a build it left behind is never what gets
measured.

A wrong or missing answer is a task failure and scores zero. A broker that cannot be reached, or a
lease that will not come up, is not the agent's fault and must not be recorded as one: the task is
left unscored instead, by exiting 2 without writing a reward.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

INFRASTRUCTURE = 2  # no reward is written: Harbor records a verifier error, not a failed task
REWARD = Path(os.environ.get("TRAJEVO_REWARD", "/logs/verifier/reward.json"))
DETAILS = REWARD.with_name("reward-details.json")
# The agent's work, as Harbor collected it, and the task's own reference files.
ARTIFACTS = Path(os.environ.get("TRAJEVO_ARTIFACTS", "/logs/artifacts"))
TASK = Path(os.environ.get("TRAJEVO_TASK") or Path(__file__).resolve().parent / "task")
EVAL = Path(os.environ.get("TRAJEVO_EVAL") or Path(__file__).resolve().parent / "eval")
# What the agent must deliver. `kernel/build/` is deliberately not among them: it is rebuilt.
DELIVERED = ("model_new_ascendc.py", "kernel")


class Infrastructure(Exception):
    """Something on our side failed. Nothing about the operator follows from it."""


def run(argv: list[str], timeout: float) -> tuple[int, str]:
    done = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def find_delivered_root(operator: str = "") -> Path | None:
    """Locate the directory holding `model_new_ascendc.py` and `kernel/`.

    Checks `TRAJEVO_ARTIFACTS` (`/logs/artifacts`) first, and when no explicit `TRAJEVO_ARTIFACTS`
    override is set, also checks Harbor's separate-verifier workspace (`Path.cwd()`, where
    relative task artifacts re-materialize)."""
    candidates = [ARTIFACTS]
    if operator:
        candidates.append(ARTIFACTS / operator)
    if "TRAJEVO_ARTIFACTS" not in os.environ:
        cwd = Path.cwd()
        if operator:
            candidates.append(cwd / operator)
        candidates.append(cwd)
    for root in candidates:
        if all((root / name).exists() for name in DELIVERED):
            return root
    return None


def assemble(work: Path, operator: str = "") -> str | None:
    """The directory the upstream scripts expect: the reference model and its cases beside the
    implementation the agent wrote. Returns why it cannot be built, or None."""
    work.mkdir(parents=True, exist_ok=True)
    cases = sorted(TASK.glob("*.json"))
    if not (TASK / "model.py").is_file() or not cases:
        raise Infrastructure(f"the task's reference files are missing from {TASK}")
    shutil.copy2(TASK / "model.py", work / "model.py")
    for case in cases:
        shutil.copy2(case, work / case.name)
    delivered = find_delivered_root(operator)
    if delivered is None:
        missing = [name for name in DELIVERED if not (ARTIFACTS / name).exists()]
        return f"the agent delivered no {', '.join(missing or DELIVERED)}"
    shutil.copy2(delivered / "model_new_ascendc.py", work / "model_new_ascendc.py")
    # Only sources: whatever the agent built is rebuilt here, so its own build output is not read.
    if (work / "kernel").exists():
        shutil.rmtree(work / "kernel")
    shutil.copytree(delivered / "kernel", work / "kernel",
                    ignore=shutil.ignore_patterns("build", "dist", "*.so", "*.whl", "*.egg-info"))
    if not any(path.is_file() for path in (work / "kernel").rglob("*")):
        return "the agent delivered an empty kernel directory"
    # Overlay canonical build/packaging mechanism files from `tests/task/skeleton/kernel/` when
    # present so the verifier always compiles with the exact same Release CMakeLists/setup/helper
    # contract (preventing agent build-script tampering or drift).
    canonical_kernel = TASK / "skeleton" / "kernel"
    if canonical_kernel.is_dir():
        for src in sorted(canonical_kernel.rglob("*")):
            if not src.is_file():
                continue
            dst = work / "kernel" / src.relative_to(canonical_kernel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return None


# What each operator type means for the comparison. The type is declared by the case data; nothing
# here reads an operator's name. `non_compute` moves data rather than computing with it, so its
# integer outputs are exact rather than within a quantisation step.
COMPARISONS = {"compute": [], "non_compute": []}


MEASURE = Path(os.environ.get("TRAJEVO_MEASURE") or Path(__file__).resolve().parent / "measure.py")


def must_exist() -> None:
    """The judging scripts are where they are expected. Without them `python3` fails with its own
    code, which would be read as the kernel being wrong — a failure of ours recorded as the agent's.
    This is the one check that has to happen before any verdict is possible."""
    if not (EVAL / "validate_ascendc_impl.py").is_file():
        raise Infrastructure(f"the degradation check is not in {EVAL}")
    if not MEASURE.is_file():
        raise Infrastructure(f"the comparison is not at {MEASURE}")


def degraded(work: Path) -> str | None:
    """Why this implementation does not really use an AscendC kernel, or None. It reads the file
    and nothing else, so it runs before anything is built: an implementation that falls back to
    torch matches the reference perfectly, and building it would prove nothing.

    The verdict is the exit code. What it printed only explains it, and a refusal that explained
    itself with nothing is still a refusal — reading emptiness as approval is how an implementation
    that computes with torch would score one."""
    code, output = run([sys.executable, str(EVAL / "validate_ascendc_impl.py"),
                        str(work / "model_new_ascendc.py")], 600)
    if code == 0:
        return None
    return output.strip()[-2000:] or f"the check refused it without saying why (exit {code})"


def bench_settings() -> dict[str, str]:
    """Read speedup gate settings from `tests/task/speedup.json` if present (env overrides take
    precedence). Absent means no speedup gate for backwards compatibility with older task packs."""
    env: dict[str, str] = {}
    marker = TASK / "speedup.json"
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise Infrastructure(f"{marker} is not readable JSON: {exc}") from exc
        if isinstance(data, dict):
            if "min_speedup" in data and data["min_speedup"] is not None:
                env["TRAJEVO_MIN_SPEEDUP"] = str(data["min_speedup"])
            if "warmup" in data and data["warmup"] is not None:
                env["TRAJEVO_BENCH_WARMUP"] = str(data["warmup"])
            if "iters" in data and data["iters"] is not None:
                env["TRAJEVO_BENCH_ITERS"] = str(data["iters"])
    for key in ("TRAJEVO_MIN_SPEEDUP", "TRAJEVO_BENCH_WARMUP", "TRAJEVO_BENCH_ITERS"):
        if key in os.environ and os.environ[key].strip():
            env[key] = os.environ[key].strip()
    return env


def measure(work: Path, operator: str, kind: str) -> tuple[bool, str, dict | None]:
    """Build the delivered kernel on this machine's device and compare it against the reference,
    case by case. Exit 2 means judging could not happen, which is ours and not the kernel's."""
    environment = {**os.environ, **bench_settings(), "TRAJEVO_WORK_DIR": str(work),
                   "TRAJEVO_OP": operator,
                   "TRAJEVO_NON_COMPUTE": "1" if kind == "non_compute" else ""}
    done = subprocess.run([sys.executable, str(MEASURE)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          timeout=5400, env=environment)
    if done.returncode == INFRASTRUCTURE:
        raise Infrastructure((report_of(done.stdout) or {}).get("why") or done.stderr.strip()[-800:])
    report = report_of(done.stdout)
    if report is None:
        raise Infrastructure(f"the comparison said nothing readable: {(done.stdout + done.stderr)[-800:]}")
    return bool(report.get("passed")), explain(report), report.get("performance")


def report_of(output: str) -> dict | None:
    for line in reversed(output.strip().splitlines()):
        try:
            found = json.loads(line)
        except ValueError:
            continue
        if isinstance(found, dict):
            return found
    return None


def explain(report: dict) -> str:
    """What happened, for whoever reads the report: the counts, then the cases that failed."""
    if not report.get("compiled"):
        return "the kernel did not compile\n" + str(report.get("build_log", ""))[-4000:]
    head = (f"{report.get('cases', 0)} cases ran, {report.get('proved', 0)} compared something, "
            f"{report.get('failed', 0)} failed")
    lines = [head]
    if dropped := report.get("dropped"):
        lines.append(f"{len(dropped)} dropped before judging: " + "; ".join(dropped[:3]))
    for item in report.get("results", []):
        if item.get("status") != "passed" and item.get("why"):
            lines.append(f"  case {item['case']} ({item['origin']}): {item['why']}")
    if perf := report.get("performance"):
        lines.append(
            f"speedup vs {perf.get('baseline', 'torch.compile')}: "
            f"{perf.get('geomean_speedup', 0):.3f}x geomean across "
            f"{perf.get('cases_timed', 0)}/{perf.get('cases_total', 0)} normal cases "
            f"(required > {perf.get('threshold', 0):.3f}x) -> "
            f"{'PASS' if perf.get('passed') else 'FAIL'}"
        )
        if perf.get("why"):
            lines.append("  " + str(perf["why"]))
    return "\n".join(lines)[-6000:]


def accuracy_settings() -> dict | None:
    """The benchmark's accuracy stage, when the task was packaged for it (`tests/task/accuracy.json`).

    Absent means the verifier judges exactly as before. Present means the delivery must additionally
    clear this stage — its build, its `Result: pass|fail` line from `verification_ascendc.py` —
    before the gates in `measure()` are even run.
    """
    marker = TASK / "accuracy.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise Infrastructure(f"{marker} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict) or not data.get("enabled"):
        return None
    script = TASK.parent / str(data.get("script") or "eval/evaluate_ascendc.sh")
    if not script.is_file():
        raise Infrastructure(f"the accuracy stage is not at {script}")
    return {"script": script, "soc_version": str(data.get("soc_version") or "Ascend910B2")}


def accuracy(work: Path, operator: str, settings: dict) -> tuple[bool, str]:
    """Build the delivery and run the benchmark's accuracy check over it.

    The check is the three-part one the benchmark defines: per-element `allclose` within
    `atol + rtol*|golden|`, at least 90% of elements inside the bucketed small/normal tolerance,
    and a mean relative error under the dtype's relative threshold — all three must hold.

    It rebuilds the kernel from the delivered sources the same way `measure()` does, so a build the
    agent left behind is never what is measured. The verdict is the `Result:` line the check prints;
    its absence, or a non-zero exit without one, is ours and not the kernel's.
    """
    environment = {**os.environ}
    environment.setdefault("ASCENDC_SOC_VERSION", settings["soc_version"])
    environment.setdefault("SOC_VERSION", settings["soc_version"])
    environment.setdefault("ASCENDC_CLEAN_BUILD", "1")
    environment.setdefault("WORKDIR", str(work))
    environment.setdefault("PYTHONWARNINGS", "ignore")
    done = subprocess.run(["bash", str(settings["script"]), str(work)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace",
                          timeout=5400, env=environment)
    output = (done.stdout or "") + (done.stderr or "")
    verdicts = [line.strip() for line in output.splitlines() if line.strip().startswith("Result:")]
    if not verdicts:
        raise Infrastructure(f"the accuracy check said nothing readable "
                             f"(exit {done.returncode}): {output.strip()[-800:]}")
    passed = verdicts[-1].split(":", 1)[-1].strip().lower().startswith("pass")
    tail = output.strip()[-6000:]
    return passed, tail


def judge(work: Path, operator: str, kind: str) -> tuple[bool, str, dict | None]:
    """What the upstream scripts say about this implementation. The order is the point: an
    implementation that computes with torch matches the reference perfectly, so measuring it would
    score one and teach a model to cheat."""
    must_exist()
    if why := degraded(work):
        return False, f"the implementation does not use an AscendC kernel:\n{why}", None
    accuracy_stage = accuracy_settings()
    if accuracy_stage is not None:
        passed, output = accuracy(work, operator, accuracy_stage)
        if not passed:
            return False, f"the benchmark's accuracy check refused it:\n{output}", None
    return measure(work, operator, kind)


def write(passed: bool, reason: str, performance: dict | None = None) -> None:
    """Harbor reads the reward; the details are for whoever asks why. `error`/`errors` keys would
    mean the grader itself failed, so a wrong answer says `reason` instead."""
    REWARD.parent.mkdir(parents=True, exist_ok=True)
    REWARD.write_text(json.dumps({"task_completed_correctly": int(passed),
                                  "partial_credit": float(passed)}) + "\n", encoding="utf-8")
    details: dict = {"passed": passed, "reason": reason}
    if performance is not None:
        details["performance"] = performance
    DETAILS.write_text(json.dumps(details, ensure_ascii=False) + "\n", encoding="utf-8")


def operator_type() -> str:
    """How this operator's output is compared, as its case data declared it: within tolerances
    (`compute`) or bit for bit (`non_compute`). A package that says nothing is compared within
    tolerances, which never rejects a kernel that is already exact."""
    marker = TASK / "type"
    kind = marker.read_text(encoding="utf-8").strip() if marker.is_file() else "compute"
    if kind not in COMPARISONS:
        raise Infrastructure(f"the task declares type {kind!r}, which names no comparison here")
    return kind


def operator_name() -> str:
    """Which operator this is: the task says so in a file, and the environment may override it."""
    named = os.environ.get("TRAJEVO_OP", "").strip()
    if named:
        return named
    marker = TASK / "operator"
    return marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""


def main() -> int:
    operator = operator_name()
    if not operator:
        print("INFRASTRUCTURE ERROR: the task does not say which operator this is", file=sys.stderr)
        return INFRASTRUCTURE
    work = Path(os.environ.get("TRAJEVO_WORK", "/tmp/judge")) / operator
    try:
        if problem := assemble(work, operator):
            write(False, problem)  # the agent delivered nothing to judge: a failed task, not a broken one
            print(problem)
            return 0
        passed, reason, performance = judge(work, operator, operator_type())
    except Infrastructure as exc:
        print(f"INFRASTRUCTURE ERROR: {exc}", file=sys.stderr)
        return INFRASTRUCTURE
    except subprocess.TimeoutExpired as exc:
        print(f"INFRASTRUCTURE ERROR: judging did not finish: {exc}", file=sys.stderr)
        return INFRASTRUCTURE
    write(passed, reason, performance=performance)
    print(f"{operator}: {'passed' if passed else 'failed'}\n{reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
