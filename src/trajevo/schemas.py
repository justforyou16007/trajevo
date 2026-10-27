"""Schemas for files written by CLI agents and by the pipeline.

Agent-written files use ``extra="ignore"`` so harmless extra keys never fail a run;
required fields and invariants are still enforced.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _AgentFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class Direction(_AgentFile):
    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")  # used as a directory name
    category: str = Field(min_length=1)
    description: str = Field(min_length=1)
    evidence_summary: str = ""
    priority: int = Field(default=3, ge=1, le=5)
    target_tasks: int = Field(default=2, ge=1)
    conversation: bool = False  # multi-turn task with a simulated user (needs user_sim.md)
    language: str | None = None  # overrides generation.language for this direction


class DirectionsFile(_AgentFile):
    directions: list[Direction] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> DirectionsFile:
        ids = [d.id.casefold() for d in self.directions]  # ids become directory names
        if len(ids) != len(set(ids)):
            raise ValueError("direction ids must be unique (ignoring case)")
        return self


class RubricItem(_AgentFile):
    id: str = Field(min_length=1)
    text: str = Field(min_length=1)
    kind: Literal["deterministic", "judgment"]
    critical: bool = False
    weight: float = Field(default=1.0, gt=0)
    how_to_verify: str = ""

    @model_validator(mode="after")
    def _deterministic_needs_check(self) -> RubricItem:
        if self.kind == "deterministic" and not self.how_to_verify.strip():
            raise ValueError(f"deterministic item {self.id!r} needs how_to_verify")
        return self


class Rubric(_AgentFile):
    title: str = Field(min_length=1)
    summary: str = ""
    items: list[RubricItem] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Rubric:
        ids = [i.id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("rubric item ids must be unique")
        if not any(i.critical for i in self.items):
            raise ValueError("at least one rubric item must be critical (it defines task success)")
        return self


class Validation(_AgentFile):
    ok: bool
    reasons: list[str] = Field(default_factory=list)


class ItemVerdict(_AgentFile):
    id: str
    passed: bool
    evidence: str = ""


class Grade(_AgentFile):
    verdicts: list[ItemVerdict]
    notes: str = ""

    @model_validator(mode="after")
    def _unique_ids(self) -> Grade:
        ids = [v.id for v in self.verdicts]
        if len(ids) != len(set(ids)):
            raise ValueError("each rubric item must be graded exactly once")
        return self


class Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    score: float
    passed: bool
    failed_items: tuple[str, ...] = ()
    missing_items: tuple[str, ...] = ()


class SftRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class SelectionItem(_AgentFile):
    """One rollout picked by curate. Paths are relative to the iteration directory."""

    task_dir: str = Field(min_length=1)
    rollout_dir: str = Field(min_length=1)
    role: Literal["chosen", "rejected"]  # chosen -> SFT; rejected -> only as the losing side of a pair
    source: str = Field(min_length=1)  # harness name, e.g. student / strong

    @model_validator(mode="after")
    def _relative(self) -> SelectionItem:
        for value in (self.task_dir, self.rollout_dir):
            parts = value.replace("\\", "/").split("/")
            if value.startswith(("/", "\\")) or ":" in value or ".." in parts:
                raise ValueError(f"path must be relative to the iteration dir: {value!r}")
        return self


class Selection(_AgentFile):
    items: list[SelectionItem]


def majority_grade(grades: list[Grade]) -> Grade:
    """Merge several judge votes item by item; ties count as failures."""
    if not grades:
        raise ValueError("need at least one grade")
    if len(grades) == 1:
        return grades[0]
    by_id: dict[str, list[ItemVerdict]] = {}
    for grade in grades:
        for verdict in grade.verdicts:
            by_id.setdefault(verdict.id, []).append(verdict)
    merged = []
    for item_id, verdicts in by_id.items():
        yes = sum(v.passed for v in verdicts)
        passed = yes * 2 > len(grades)
        evidence = " | ".join(v.evidence for v in verdicts if v.evidence)
        merged.append(ItemVerdict(id=item_id, passed=passed, evidence=evidence))
    return Grade(verdicts=merged, notes=f"majority of {len(grades)} votes")


def compute_outcome(rubric: Rubric, grade: Grade, pass_threshold: float) -> Outcome:
    """Score = passed weight / total weight; pass needs every critical item and the threshold."""
    verdicts = {v.id: v.passed for v in grade.verdicts}
    total = sum(item.weight for item in rubric.items)
    got = sum(item.weight for item in rubric.items if verdicts.get(item.id, False))
    failed = tuple(i.id for i in rubric.items if i.id in verdicts and not verdicts[i.id])
    missing = tuple(i.id for i in rubric.items if i.id not in verdicts)
    critical_ok = all(verdicts.get(i.id, False) for i in rubric.items if i.critical)
    score = got / total
    return Outcome(
        score=round(score, 4),
        passed=critical_ok and score >= pass_threshold,
        failed_items=failed,
        missing_items=missing,
    )
