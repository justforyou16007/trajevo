from __future__ import annotations

import pytest
from pydantic import ValidationError

from trajevo.schemas import (
    DirectionsFile,
    Grade,
    ItemVerdict,
    Rubric,
    RubricItem,
    compute_outcome,
    majority_grade,
)


def _rubric() -> Rubric:
    return Rubric(
        title="t",
        items=[
            RubricItem(id="a", text="x", kind="deterministic", critical=True, weight=2, how_to_verify="cat x"),
            RubricItem(id="b", text="y", kind="judgment", weight=1),
            RubricItem(id="c", text="z", kind="judgment", weight=1),
        ],
    )


def _grade(**passed: bool) -> Grade:
    return Grade(verdicts=[ItemVerdict(id=k, passed=v) for k, v in passed.items()])


def test_deterministic_item_requires_check() -> None:
    with pytest.raises(ValidationError, match="how_to_verify"):
        RubricItem(id="a", text="x", kind="deterministic")


def test_rubric_ids_unique() -> None:
    item = RubricItem(id="a", text="x", kind="judgment")
    with pytest.raises(ValidationError, match="unique"):
        Rubric(title="t", items=[item, item])


def test_directions_ids_unique_and_extra_keys_ignored() -> None:
    d = {"id": "x", "category": "c", "description": "d", "language": "en", "unexpected": 1}
    assert DirectionsFile.model_validate({"directions": [d]}).directions[0].id == "x"
    with pytest.raises(ValidationError):
        DirectionsFile.model_validate({"directions": [d, d]})


def test_outcome_weighted_and_critical() -> None:
    rubric = _rubric()
    full = compute_outcome(rubric, _grade(a=True, b=True, c=True), 0.8)
    assert full.passed and full.score == 1.0
    no_critical = compute_outcome(rubric, _grade(a=False, b=True, c=True), 0.0)
    assert not no_critical.passed and no_critical.failed_items == ("a",)
    below = compute_outcome(rubric, _grade(a=True, b=False, c=False), 0.8)
    assert below.score == 0.5 and not below.passed
    missing = compute_outcome(rubric, _grade(a=True, b=True), 0.7)
    assert missing.missing_items == ("c",) and missing.score == 0.75 and missing.passed


def test_majority_grade_ties_fail() -> None:
    merged = majority_grade([_grade(a=True, b=True), _grade(a=False, b=True)])
    verdicts = {v.id: v.passed for v in merged.verdicts}
    assert verdicts == {"a": False, "b": True}
    three = majority_grade([_grade(a=True), _grade(a=False), _grade(a=True)])
    assert three.verdicts[0].passed
    with pytest.raises(ValueError):
        majority_grade([])


def test_direction_conversation_and_selection_paths() -> None:
    from trajevo.schemas import Direction, Selection

    assert Direction(id="d", category="c", description="x", language="en").conversation is False
    assert Direction(id="d", category="c", description="x", conversation=True, language="en").language == "en"
    item = {"task_dir": "tasks/t", "rollout_dir": "tasks/t/rollouts/r", "role": "chosen", "source": "student"}
    assert Selection.model_validate({"items": [item]}).items[0].role == "chosen"
    for bad in ({"task_dir": "/abs"}, {"rollout_dir": "tasks/../../x"}, {"task_dir": "C:/x"}, {"role": "maybe"}):
        with pytest.raises(ValidationError):
            Selection.model_validate({"items": [{**item, **bad}]})


def test_shipped_seeds_skills_and_prompts_are_valid() -> None:
    from pathlib import Path

    from trajevo.check import check_directions, check_skill

    root = Path(__file__).resolve().parents[1]
    assert check_directions(root / "configs" / "seeds" / "directions.example.json") == []
    for skill in (root / "skills").iterdir():
        assert check_skill(skill) == [], skill.name
    stages = {"runbook", "feedback", "design", "build", "validate", "rollout", "grade", "curate", "sim_contract"}
    assert stages <= {p.stem for p in (root / "prompts").glob("*.md")}
    assert "{done_marker}" in (root / "prompts" / "sim_contract.md").read_text(encoding="utf-8")
