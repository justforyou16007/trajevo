"""export's task-level gate: the review verdict and the strong-model pass are evidence too."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import Env, base_config
from trajevo import spawn, trace
from trajevo.config import Config
from trajevo.export import strong_pass_problem, task_problems, validation_provenance
from trajevo.storage import file_digest, read_json, task_digest, tree_digest, write_json

RUBRIC = {"title": "t", "items": [{"id": "r1", "text": "result.txt says done", "kind": "deterministic",
                                   "critical": True, "how_to_verify": "cat result.txt"}]}


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config.model_validate(base_config(tmp_path, "http://x"))


def _task(tmp_path: Path, conversation: bool = False) -> Path:
    task = tmp_path / "tasks" / "t1"
    (task / "workspace").mkdir(parents=True)
    (task / "workspace" / "data.csv").write_text("a,b\n", encoding="utf-8")
    (task / "instruction.md").write_text("[EASY] Write result.txt.", encoding="utf-8")
    write_json(task / "rubric.json", RUBRIC)
    write_json(task / "direction.json", {"id": "d", "category": "c", "description": "x", "language": "en", "conversation": conversation})
    if conversation:
        (task / "user_sim.md").write_text("Persona: busy.", encoding="utf-8")
    return task


def _record(directory: Path, role: str, inputs: dict[str, str], outputs: dict[str, str], n: int = 0, **extra) -> None:
    write_json(directory / ".trajevo" / f"{role}-{n}.spawn.json",
               {"ok": True, "role": role, "attempt": str(n), "returncode": 0, "timed_out": False,
                "inputs": inputs, "outputs": outputs, **extra})


def _review(task: Path, ok: bool = True, include_sim: bool = True, **extra) -> None:
    out = task / "validation" / "validation.json"
    write_json(out, {"ok": ok, "reasons": []})
    inputs = {"workspace": tree_digest(task / "workspace"), "rubric.json": file_digest(task / "rubric.json"),
              "instruction.md": file_digest(task / "instruction.md")}
    if include_sim and (task / "user_sim.md").exists():
        inputs["user_sim.md"] = file_digest(task / "user_sim.md")
    _record(out.parent, "validator", inputs, {"validation.json": file_digest(out)}, **extra)


def _grade(task: Path, rollout: Path, passed: bool) -> None:
    grade = rollout / "grades" / "judge_0" / "grade.json"
    write_json(grade, {"verdicts": [{"id": "r1", "passed": passed, "evidence": "x"}]})
    _record(grade.parent, "judge", {"workspace": tree_digest(rollout / "workspace"),
                                     "transcript.md": file_digest(rollout / "transcript.md"),
                                     "rubric.json": file_digest(task / "rubric.json"),
                                     "instruction.md": file_digest(task / "instruction.md")},
            {"grade.json": file_digest(grade)})


async def _strong(env: Env, task: Path, passed: bool, name: str = "strong-0", harness: str = "strong",
                  extra_turn: bool = False) -> Path:
    """A real attempt through the fake CLI, traced and graded like the runbook does."""
    rollout = task / "rollouts" / name
    await spawn.open_session(env.config, harness, task, rollout)
    await spawn.run_turn(env.config, rollout)
    if extra_turn:
        await spawn.run_turn(env.config, rollout, "Hint: check the header.")
    await spawn.close_session(env.config, rollout)
    state = read_json(rollout / "session.json")
    write_json(rollout / "session.json", {**state, "task_sha256": task_digest(task)})  # as if unpacked from a bundle
    trace.trace_rollout(env.config, rollout)
    _grade(task, rollout, passed)
    return rollout


def test_a_current_ok_review_passes(tmp_path: Path, config: Config) -> None:
    task = _task(tmp_path, conversation=True)
    _review(task)
    assert validation_provenance(config, task) is None


@pytest.mark.parametrize("break_it,match", [
    (lambda t: None, "missing"),
    (lambda t: _review(t, ok=False), "rejected the task"),
    (lambda t: (_review(t), (t / "workspace" / "data.csv").write_text("changed")), "changed after review"),
    (lambda t: (_review(t), (t / "user_sim.md").write_text("Persona: other.")), "changed after review"),
    (lambda t: _review(t, include_sim=False), "changed after review"),  # the review never saw user_sim.md
    (lambda t: (_review(t), write_json(t / "validation" / "validation.json", {"ok": True, "reasons": ["hand"]})),
     "not the file the validator session produced"),
    (lambda t: (_review(t), _review(t, n=1)), "exactly one successful"),
    (lambda t: _review(t, timed_out=True), "exactly one successful"),
])
def test_review_evidence_is_refused(tmp_path: Path, config: Config, break_it, match: str) -> None:
    task = _task(tmp_path, conversation=True)
    break_it(task)
    assert match in (validation_provenance(config, task) or "")


def test_a_review_by_another_role_is_refused(tmp_path: Path, config: Config) -> None:
    task = _task(tmp_path)
    out = task / "validation" / "validation.json"
    write_json(out, {"ok": True, "reasons": []})
    _record(out.parent, "designer", {}, {"validation.json": file_digest(out)})
    assert "'validator'" in (validation_provenance(config, task) or "")


async def test_strong_pass_is_required(env: Env, tmp_path: Path) -> None:
    config = env.config
    task = _task(tmp_path)
    assert "no attempt found" in (strong_pass_problem(config, task) or "")
    await _strong(env, task, passed=False)
    await _strong(env, task, passed=True, name="student-0", harness="student")  # students do not count
    problem = strong_pass_problem(config, task) or ""
    assert "strong-0: did not pass" in problem and "student-0" not in problem
    retry = await _strong(env, task, passed=True, name="strong-0-retry2")  # any clean strong attempt may be the one
    assert strong_pass_problem(config, task) is None
    grade = retry / "grades" / "judge_0" / "grade.json"
    write_json(grade, {"verdicts": [{"id": "r1", "passed": True, "evidence": "edited"}]})
    assert "not the file the judge session produced" in (strong_pass_problem(config, task) or "")


async def test_a_strong_pass_on_an_older_version_does_not_count(env: Env, tmp_path: Path) -> None:
    task = _task(tmp_path)
    await _strong(env, task, passed=True)
    assert strong_pass_problem(env.config, task) is None
    (task / "workspace" / "data.csv").write_text("a,b,c\n", encoding="utf-8")  # rebuilt after the strong attempt
    assert "current version of the task" in (strong_pass_problem(env.config, task) or "")


async def test_a_hinted_strong_attempt_does_not_count(env: Env, tmp_path: Path) -> None:
    task = _task(tmp_path)
    await _strong(env, task, passed=True, extra_turn=True)
    assert "had 2 turns" in (strong_pass_problem(env.config, task) or "")


async def test_an_unreadable_attempt_does_not_hide_a_passing_one(env: Env, tmp_path: Path) -> None:
    task = _task(tmp_path)
    broken = task / "rollouts" / "strong-0"
    broken.mkdir(parents=True)
    write_json(broken / "session.json", {"harness": "strong"})
    (broken / "gateway.jsonl").write_bytes(b"\xff\xfe not json")
    (broken / "grades" / "judge_0" / ".trajevo").mkdir(parents=True)
    (broken / "grades" / "judge_0" / ".trajevo" / "judge-0.spawn.json").write_text("{broken", encoding="utf-8")
    (broken / "grades" / "judge_0" / "grade.json").write_text("{}", encoding="utf-8")
    await _strong(env, task, passed=True, name="strong-1")
    assert strong_pass_problem(env.config, task) is None


def test_task_problems_collects_everything_and_can_skip_the_strong_pass(tmp_path: Path, config: Config) -> None:
    task = _task(tmp_path)
    problems = " ".join(task_problems(config, task, "idx"))
    assert "leakage" in problems and "not reviewed" in problems and "no rollout of" in problems
    relaxed = config.model_copy(update={"validation": config.validation.model_copy(update={"require_strong_pass": False})})
    assert "no rollout of" not in " ".join(task_problems(relaxed, task, "idx"))


def test_validation_output_must_stay_in_the_task(tmp_path: Path) -> None:
    from pydantic import ValidationError

    for bad in ("../x/validation.json", "validation.json", "/elsewhere/v.json", "C:x/v.json", "C:/x/v.json"):
        with pytest.raises(ValidationError, match="validation.output"):
            Config.model_validate({**base_config(tmp_path, "http://x"), "validation": {"output": bad}})



async def test_rollout_grades_must_come_from_an_audited_judge(env: Env, tmp_path: Path) -> None:
    from trajevo.export import grade_provenance

    task = _task(tmp_path)
    rollout = await _strong(env, task, passed=True)
    grade = rollout / "grades" / "judge_0" / "grade.json"
    record = next((grade.parent / ".trajevo").glob("*.spawn.json"))
    write_json(record, {**read_json(record), "endpoint": "teacher", "model": "cheap-judge", "prompt_sha256": "p"})
    assert grade_provenance(env.config, task, rollout, grade) is None  # no audit: not enforced
    audited = frozenset({("teacher", "careful-judge", "p")})
    assert "did not cover" in (grade_provenance(env.config, task, rollout, grade, audited) or "")
    lenient_prompt = frozenset({("teacher", "cheap-judge", "another prompt")})
    assert "did not cover" in (grade_provenance(env.config, task, rollout, grade, lenient_prompt) or "")
    assert grade_provenance(env.config, task, rollout, grade, frozenset({("teacher", "cheap-judge", "p")})) is None
    inputs = read_json(record)["inputs"]
    write_json(record, {**read_json(record), "inputs": {**inputs, "blueprint.json": "x"}})  # a fifth input
    assert "exactly" in (grade_provenance(env.config, task, rollout, grade) or "")
