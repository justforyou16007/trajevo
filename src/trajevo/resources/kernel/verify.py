#!/usr/bin/env python3
"""Judge one generated Ascend operator, from the files the agent delivered.

The judging itself is not ours. Two scripts of the upstream benchmark decide it, unmodified, and
what they decide is read from their exit codes rather than their output: their own authors note
that the output of a run can be polluted (several processes share the stream, and a line can come
back cut in half), which is why their verifier writes JSON to a file instead. An exit code cannot
be cut in half.

    validate_ascendc_impl.py    does the implementation really use an AscendC kernel?
    evaluate_ascendc.sh         does it compile, and do its numbers match the reference?

Both are kept verbatim in `eval/` beside this file, with their upstream origin and licence
(`eval/upstream.json`, `eval/LICENSE.ascendopgensft`). Judging with the same scripts that made the
data this work follows means its results can be told against that data; a reimplementation would
be a second yardstick, and two yardsticks measure nothing.

The order matters. An implementation that quietly falls back to torch passes the numbers perfectly
and teaches a model to cheat, so it is refused before anything is measured.

Neither script runs here: this container has no accelerator. It borrows one from the broker
(`gpuctl`), sends the agent's sources into that lease, and runs them there. The lease is a fresh
one, so nothing the agent installed while it worked can reach the judging — and the kernel is built
again from source here, so a build the agent left behind is never what gets measured.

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

# `gpuctl` exits with the command's own code, except for this one, which is gpuctl itself failing.
GPUCTL_OWN_FAILURE = 125
INFRASTRUCTURE = 2  # no reward is written: Harbor records a verifier error, not a failed task
REWARD = Path(os.environ.get("TRAJEVO_REWARD", "/logs/verifier/reward.json"))
DETAILS = REWARD.with_name("reward-details.json")
# The agent's work, as Harbor collected it, and the task's own reference files.
ARTIFACTS = Path(os.environ.get("TRAJEVO_ARTIFACTS", "/logs/artifacts"))
TASK = Path(os.environ.get("TRAJEVO_TASK", "/tests/task"))
EVAL = Path(os.environ.get("TRAJEVO_EVAL", "/opt/trajevo/ascend-eval"))
GPUCTL = os.environ.get("TRAJEVO_GPUCTL", "/opt/trajevo/gpuctl.py")
# What the agent must deliver. `kernel/build/` is deliberately not among them: it is rebuilt.
DELIVERED = ("model_new_ascendc.py", "kernel")


class Infrastructure(Exception):
    """Something on our side failed. Nothing about the operator follows from it."""


def run(argv: list[str], timeout: float) -> tuple[int, str]:
    done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def gpuctl(*args: str, timeout: float = 7200) -> tuple[int, str]:
    """One gpuctl call. Its own failure is ours, never the operator's."""
    code, output = run([sys.executable, GPUCTL, *args], timeout)
    if code == GPUCTL_OWN_FAILURE:
        raise Infrastructure(f"gpuctl {args[0]}: {output.strip()[-800:]}")
    return code, output


def assemble(work: Path) -> str | None:
    """The directory the upstream scripts expect: the reference model and its cases beside the
    implementation the agent wrote. Returns why it cannot be built, or None."""
    work.mkdir(parents=True, exist_ok=True)
    cases = sorted(TASK.glob("*.json"))
    if not (TASK / "model.py").is_file() or not cases:
        raise Infrastructure(f"the task's reference files are missing from {TASK}")
    shutil.copy2(TASK / "model.py", work / "model.py")
    for case in cases:
        shutil.copy2(case, work / case.name)
    missing = [name for name in DELIVERED if not (ARTIFACTS / name).exists()]
    if missing:
        return f"the agent delivered no {', '.join(missing)}"
    shutil.copy2(ARTIFACTS / "model_new_ascendc.py", work / "model_new_ascendc.py")
    # Only sources: whatever the agent built is rebuilt here, so its own build output is not read.
    shutil.copytree(ARTIFACTS / "kernel", work / "kernel",
                    ignore=shutil.ignore_patterns("build", "dist", "*.so", "*.whl", "*.egg-info"))
    if not any(path.is_file() for path in (work / "kernel").rglob("*")):
        return "the agent delivered an empty kernel directory"
    return None


# What each operator type asks the upstream verifier for. The type is declared by the case data;
# nothing here reads an operator's name.
COMPARISONS = {"compute": [], "non_compute": ["--non-compute"]}


def degraded(work: Path) -> str | None:
    """Why this implementation does not really use an AscendC kernel, or None. The upstream check
    reads the file and nothing else, so it runs here: an implementation that falls back to torch is
    refused without a device ever being borrowed for it.

    The verdict is the exit code. What it printed only explains it, and a refusal that explained
    itself with nothing is still a refusal — reading emptiness as approval is how an implementation
    that computes with torch would score one."""
    code, output = run([sys.executable, str(EVAL / "validate_ascendc_impl.py"),
                        str(work / "model_new_ascendc.py")], 600)
    if code == 0:
        return None
    return output.strip()[-2000:] or f"the check refused it without saying why (exit {code})"


def measure(work: Path, operator: str, kind: str) -> tuple[bool, str]:
    """Build the delivered kernel on a device and compare its numbers against the reference.

    This holds one lease across several commands, because they share a workspace: the scripts and
    the sources have to be on the device the build runs on. Everything else borrows per command.
    """
    gpuctl("acquire")
    try:
        remote = f"/work/{operator}"
        gpuctl("put", str(EVAL), "/work/eval")
        gpuctl("put", str(work), remote)
        code, output = gpuctl("exec", "--timeout", "5400", "--", "bash",
                              "/work/eval/evaluate_ascendc.sh", remote, *COMPARISONS[kind])
        return code == 0, output.strip()[-6000:]
    finally:
        # The device goes back even when the judging raised; the next task is already waiting.
        try:
            gpuctl("release")
        except Exception:
            pass


def judge(work: Path, operator: str, kind: str) -> tuple[bool, str]:
    """What the upstream scripts say about this implementation. The order is the point: an
    implementation that computes with torch matches the reference perfectly, so measuring it would
    score one and teach a model to cheat."""
    if why := degraded(work):
        return False, f"the implementation does not use an AscendC kernel:\n{why}"
    return measure(work, operator, kind)


def write(passed: bool, reason: str) -> None:
    """Harbor reads the reward; the details are for whoever asks why. `error`/`errors` keys would
    mean the grader itself failed, so a wrong answer says `reason` instead."""
    REWARD.parent.mkdir(parents=True, exist_ok=True)
    REWARD.write_text(json.dumps({"task_completed_correctly": int(passed),
                                  "partial_credit": float(passed)}) + "\n", encoding="utf-8")
    DETAILS.write_text(json.dumps({"passed": passed, "reason": reason}, ensure_ascii=False) + "\n",
                       encoding="utf-8")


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
        if problem := assemble(work):
            write(False, problem)  # the agent delivered nothing to judge: a failed task, not a broken one
            print(problem)
            return 0
        passed, reason = judge(work, operator, operator_type())
    except Infrastructure as exc:
        print(f"INFRASTRUCTURE ERROR: {exc}", file=sys.stderr)
        return INFRASTRUCTURE
    except subprocess.TimeoutExpired as exc:
        print(f"INFRASTRUCTURE ERROR: judging did not finish: {exc}", file=sys.stderr)
        return INFRASTRUCTURE
    write(passed, reason)
    print(f"{operator}: {'passed' if passed else 'failed'}\n{reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
