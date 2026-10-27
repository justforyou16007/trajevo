"""check: schema gates with structured reasons, and the one place pass/fail is computed."""

from __future__ import annotations

from pathlib import Path

import pytest

from trajevo import check
from trajevo.storage import write_json

RUBRIC = {"title": "t", "items": [
    {"id": "a", "text": "x", "kind": "deterministic", "critical": True, "weight": 2, "how_to_verify": "cat x"},
    {"id": "b", "text": "y", "kind": "judgment", "weight": 1},
]}


def _grade(path: Path, **passed: bool) -> Path:
    write_json(path, {"verdicts": [{"id": k, "passed": v} for k, v in passed.items()]})
    return path


def test_model_checks_report_field_paths(tmp_path: Path) -> None:
    write_json(tmp_path / "d.json", {"directions": [{"id": "x", "category": "c"}]})
    problems = check.check_directions(tmp_path / "d.json")
    assert problems and "description" in problems[0]
    assert check.check_rubric(tmp_path / "missing.json") == ["missing.json was not written"]
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert "not valid JSON" in check.check_rubric(tmp_path / "bad.json")[0]
    write_json(tmp_path / "r.json", {"title": "t", "items": [{"id": "a", "text": "x", "kind": "judgment"}]})
    assert "critical" in check.check_rubric(tmp_path / "r.json")[0]
    write_json(tmp_path / "v.json", {"ok": True})
    assert check.check_validation(tmp_path / "v.json") == []


def test_grade_coverage_and_outcome(tmp_path: Path) -> None:
    write_json(tmp_path / "rubric.json", RUBRIC)
    rubric = tmp_path / "rubric.json"
    assert "missing verdicts" in check.check_grade(_grade(tmp_path / "g0.json", a=True), rubric)[0]
    assert "unknown items" in check.check_grade(_grade(tmp_path / "g1.json", a=True, b=True, z=True), rubric)[0]
    votes = [_grade(tmp_path / "v1.json", a=True, b=True), _grade(tmp_path / "v2.json", a=True, b=False),
             _grade(tmp_path / "v3.json", a=False, b=True)]
    outcome, problems = check.outcome_from_files(rubric, votes, 0.8)
    assert not problems and outcome is not None and outcome.passed and outcome.score == 1.0
    outcome, _ = check.outcome_from_files(rubric, votes[1:], 0.8)  # a: tie -> fail
    assert outcome is not None and not outcome.passed
    assert check.outcome_from_files(rubric, [], 0.8) == (None, ["no grade files"])


def test_selection_paths(tmp_path: Path) -> None:
    (tmp_path / "tasks" / "t1" / "rollouts" / "r1").mkdir(parents=True)
    item = {"task_dir": "tasks/t1", "rollout_dir": "tasks/t1/rollouts/r1", "role": "chosen", "source": "student"}
    write_json(tmp_path / "s.json", {"items": [item, {**item, "rollout_dir": "tasks/t1/rollouts/nope"}]})
    assert check.check_selection(tmp_path / "s.json", tmp_path) == ["items[1].rollout_dir: tasks/t1/rollouts/nope does not exist"]
    write_json(tmp_path / "s2.json", {"items": [{**item, "task_dir": "../outside"}]})
    assert "relative" in check.check_selection(tmp_path / "s2.json", tmp_path)[0]


def test_skill_structure(tmp_path: Path) -> None:
    skill = tmp_path / "s"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\nbody", encoding="utf-8")
    assert check.check_skill(skill) == []
    (skill / "notes.txt").write_text("x")
    assert "only SKILL.md" in check.check_skill(skill)[0]
    (skill / "notes.txt").unlink()
    (skill / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    assert "frontmatter" in check.check_skill(skill)[0]
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n" + "x" * 5000, encoding="utf-8")
    assert "exceeds" in check.check_skill(skill, max_bytes=1024)[0]


def test_output_check_specs(tmp_path: Path) -> None:
    write_json(tmp_path / "rubric.json", RUBRIC)
    _grade(tmp_path / "grade.json", a=True, b=True)
    assert check.parse_output_check("grade:grade.json@rubric.json")(tmp_path) == []
    assert check.parse_output_check("rubric:rubric.json")(tmp_path) == []
    assert check.parse_output_check("exists:nope.md")(tmp_path) == ["nope.md was not written"]
    for bad in ("rubric", "grade:grade.json", "magic:x"):
        with pytest.raises(ValueError):
            check.parse_output_check(bad)


def test_check_task_and_conversation_consistency(tmp_path: Path) -> None:
    task = tmp_path / "t"
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text("do it", encoding="utf-8")
    write_json(task / "rubric.json", RUBRIC)
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x", "conversation": True})
    assert check.check_task(task) == ["direction asks for a conversation but user_sim.md is missing"]
    (task / "user_sim.md").write_text("Persona", encoding="utf-8")
    assert check.check_task(task) == []
    write_json(task / "direction.json", {"id": "d-1", "category": "c", "description": "x"})
    assert check.check_task(task) == ["user_sim.md exists but the direction is not a conversation"]
    write_json(task / "direction.json", {"id": "../bad", "category": "c", "description": "x"})
    assert "id" in check.check_task(task)[0]


def test_selection_rejects_duplicates(tmp_path: Path) -> None:
    (tmp_path / "tasks" / "t1" / "rollouts" / "r1").mkdir(parents=True)
    item = {"task_dir": "tasks/t1", "rollout_dir": "tasks/t1/rollouts/r1", "role": "chosen", "source": "student"}
    write_json(tmp_path / "s.json", {"items": [item, dict(item)]})
    assert "more than once" in check.check_selection(tmp_path / "s.json", tmp_path)[0]


def test_skill_extra_entries_are_refused_and_hashed(tmp_path: Path) -> None:
    from trajevo.spawn import skill_digest

    skill = tmp_path / "s"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: s\ndescription: d\n---\n", encoding="utf-8")
    write_json(skill / "_meta.json", {"sha256": "x"})
    assert check.check_skill(skill) == []
    before = skill_digest(skill)
    write_json(skill / "_meta.json", {"sha256": "y", "review": {"decision": "approve"}})
    assert skill_digest(skill) == before  # bookkeeping does not change the content hash
    (skill / "_payload").mkdir()
    (skill / "_payload" / "run.sh").write_text("echo hi")
    assert "only SKILL.md" in " ".join(check.check_skill(skill))
    assert skill_digest(skill) != before  # and anything else that would be assembled does
