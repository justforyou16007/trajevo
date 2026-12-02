from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

VERIFY = Path(__file__).resolve().parents[1] / "src/trajevo/resources/kernel/verify.py"
INFRASTRUCTURE = 2

# What the two upstream scripts are asked, and what a stand-in for them is told to answer.
AST_CHECK = "validate_ascendc_impl.py"
EVALUATE = "evaluate_ascendc.sh"


def scripted(place: Path, name: str, code: int, log: Path) -> None:
    """One of the upstream scripts, standing in: it records that it ran and exits as the test says.

    Both are run directly now — this environment is the one with the device — so what is under test
    is whether their verdicts are read correctly, not how they are reached.
    """
    body = (f'import json, pathlib, sys\n'
            f'pathlib.Path({str(log)!r}).open("a").write(json.dumps([{name!r}] + sys.argv[1:]) + "\\n")\n'
            f'print("ran {name}")\n'
            f'raise SystemExit({code})\n')
    if name.endswith(".sh"):
        place.write_text(f'#!/bin/sh\nexec python3 -c {shlex.quote(body)} "$@"\n', encoding="utf-8")
    else:
        place.write_text(body, encoding="utf-8")
    place.chmod(0o755)


def layout(tmp_path: Path, delivered: bool = True, kernel_files: bool = True,
           kind: str | None = "compute", degenerate: bool = False) -> dict[str, Path]:
    task, artifacts, eval_dir = tmp_path / "task", tmp_path / "artifacts", tmp_path / "eval"
    for directory in (task, artifacts, eval_dir):
        directory.mkdir(parents=True, exist_ok=True)
    (task / "model.py").write_text("class Model: pass\n", encoding="utf-8")
    (task / "10_Relu.json").write_text('{"inputs": []}\n', encoding="utf-8")
    (task / "operator").write_text("10_Relu\n", encoding="utf-8")
    if kind is not None:
        (task / "type").write_text(kind + "\n", encoding="utf-8")
    # The degradation check reads the delivered file; `torch.relu` in it is what it refuses.
    (eval_dir / AST_CHECK).write_text(
        f'import json, pathlib, sys\n'
        f'pathlib.Path({str(tmp_path / "calls.jsonl")!r}).open("a").write(json.dumps([{AST_CHECK!r}]) + "\\n")\n'
        f"raise SystemExit(int('torch.relu' in open(sys.argv[1]).read()))\n", encoding="utf-8")
    if delivered:
        # `torch.relu` in it is what the stand-in degradation check refuses.
        body = "class ModelNew: pass  # torch.relu\n" if degenerate else "class ModelNew: pass\n"
        (artifacts / "model_new_ascendc.py").write_text(body, encoding="utf-8")
        kernel = artifacts / "kernel"
        (kernel / "op_host").mkdir(parents=True, exist_ok=True)
        if kernel_files:
            (kernel / "op_host/relu.cpp").write_text("// host\n", encoding="utf-8")
        # Build output the agent left behind: never read, always rebuilt.
        (kernel / "build").mkdir(exist_ok=True)
        (kernel / "build/relu.so").write_text("stale\n", encoding="utf-8")
    return {"task": task, "artifacts": artifacts, "eval": eval_dir}


def judge(tmp_path: Path, answers: dict[str, int], **changes) -> tuple[int, str, dict | None]:
    places = layout(tmp_path, **changes)
    for name, code in answers.items():
        scripted(places["eval"] / name, name, code, tmp_path / "calls.jsonl")
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    scored = json.loads(reward.read_text()) if reward.is_file() else None
    return done.returncode, done.stdout + done.stderr, scored


def calls(tmp_path: Path) -> list[list[str]]:
    log = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def test_a_kernel_that_compiles_and_matches_scores_one(tmp_path):
    code, _, scored = judge(tmp_path, {EVALUATE: 0})
    assert code == 0 and scored == {"task_completed_correctly": 1, "partial_credit": 1.0}


def test_a_kernel_whose_numbers_are_wrong_scores_zero(tmp_path):
    code, output, scored = judge(tmp_path, {EVALUATE: 1})
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "failed" in output


def test_an_implementation_that_falls_back_to_torch_is_never_measured(tmp_path):
    """Such an implementation matches the reference perfectly, so measuring it proves nothing: it
    would score one and teach a model to cheat."""
    code, output, scored = judge(tmp_path, {EVALUATE: 0}, degenerate=True)
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "does not use an AscendC kernel" in output
    assert [c[0] for c in calls(tmp_path)] == [AST_CHECK]  # nothing was built


def test_a_refusal_that_explains_itself_with_nothing_is_still_a_refusal(tmp_path):
    """Reading an empty explanation as approval is how an implementation that computes with torch
    would score one: the verdict is the exit code, and the output only explains it."""
    places = layout(tmp_path, degenerate=True)
    (places["eval"] / AST_CHECK).write_text("raise SystemExit(1)\n", encoding="utf-8")  # says nothing
    scripted(places["eval"] / EVALUATE, EVALUATE, 0, tmp_path / "calls.jsonl")
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    assert done.returncode == 0
    assert json.loads(reward.read_text())["task_completed_correctly"] == 0
    assert "without saying why" in done.stdout + done.stderr
    assert not calls(tmp_path)  # and nothing was built


def test_delivering_nothing_is_a_failed_task_not_a_broken_one(tmp_path):
    code, output, scored = judge(tmp_path, {EVALUATE: 0}, delivered=False)
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "delivered no" in output
    assert not calls(tmp_path)  # nothing was run to judge nothing


def test_an_empty_kernel_directory_is_a_failed_task(tmp_path):
    code, output, scored = judge(tmp_path, {EVALUATE: 0}, kernel_files=False)
    assert code == 0 and scored["task_completed_correctly"] == 0 and "empty kernel" in output


def test_judging_that_could_not_run_leaves_the_task_unscored(tmp_path):
    """Our own trouble must not be recorded as the agent being unable to write a kernel."""
    places = layout(tmp_path)
    assert not (places["eval"] / EVALUATE).exists()  # the script is not there to run
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    assert done.returncode == INFRASTRUCTURE
    assert not reward.is_file()  # no reward: Harbor records a verifier error, not a failed task
    assert "INFRASTRUCTURE ERROR" in done.stdout + done.stderr


def test_the_kernel_is_built_again_from_the_delivered_sources(tmp_path):
    judge(tmp_path, {EVALUATE: 0})
    sent = tmp_path / "work/10_Relu"
    assert (sent / "kernel/op_host/relu.cpp").is_file()
    assert not (sent / "kernel/build").exists()  # whatever the agent built is not what is measured
    assert (sent / "model.py").is_file() and (sent / "10_Relu.json").is_file()


def test_a_wrong_answer_never_reads_as_the_grader_failing(tmp_path):
    """`error`/`errors` in the details mean the grader broke; a wrong kernel must not look like that."""
    judge(tmp_path, {EVALUATE: 1})
    details = json.loads((tmp_path / "logs/verifier/reward-details.json").read_text())
    assert "reason" in details and not {"error", "errors"} & set(details)


def test_the_declared_type_chooses_the_comparison(tmp_path):
    """`non_compute` means bit for bit; the upstream verifier takes that as a flag."""
    judge(tmp_path, {EVALUATE: 0}, kind="non_compute")
    measuring = [c for c in calls(tmp_path) if c[0] == EVALUATE][0]
    assert "--non-compute" in measuring


def test_without_that_type_the_comparison_is_within_tolerances(tmp_path):
    """Which never rejects a kernel that is already exact, so it is the safe thing to default to."""
    for kind in ("compute", None):  # declared, and a package that says nothing
        spot = tmp_path / str(kind)
        spot.mkdir()
        judge(spot, {EVALUATE: 0}, kind=kind)
        measuring = [c for c in calls(spot) if c[0] == EVALUATE][0]
        assert "--non-compute" not in measuring


def test_a_type_naming_no_comparison_leaves_the_task_unscored(tmp_path):
    """Acting on it would mean picking a comparison for it, which is the guess the field removes."""
    code, output, scored = judge(tmp_path, {EVALUATE: 0}, kind="bitwise")
    assert code == INFRASTRUCTURE and scored is None
    assert "names no comparison" in output
