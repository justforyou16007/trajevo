"""Schemas for files written by CLI agents and by the pipeline.

Agent-written files use ``extra="ignore"`` so harmless extra keys never fail a run;
required fields and invariants are still enforced.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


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
    # the language the tasks are written in, read off the evaluation data by feedback (design
    # and build never see that data, so they cannot infer it themselves)
    language: str = Field(min_length=1)
    # new_capability: a gap seen in the external evaluation. Derived from an earlier task
    # (derived_from = "iter_NNN/tasks/<task>" under run_root, round = depth in that lineage):
    # hardening when the student always solved it, easing when it never did.
    kind: Literal["new_capability", "hardening", "easing"] = "new_capability"
    derived_from: str | None = None
    round: int | None = Field(default=None, ge=1)
    continues: list[str] = Field(default_factory=list)  # earlier direction ids this one continues
    rationale: str = ""

    @field_validator("derived_from", mode="before")
    @classmethod
    def _one_spelling(cls, value: object) -> object:
        """One spelling per task, so "derived once" and lineages compare reliably."""
        if not isinstance(value, str):
            return value
        parts = [p for p in value.replace("\\", "/").split("/") if p not in ("", ".")]
        return "/".join(parts)

    @model_validator(mode="after")
    def _lineage_fields(self) -> Direction:
        if self.kind != "new_capability":
            if not self.derived_from or self.round is None:
                raise ValueError(f"{self.kind} direction {self.id!r} needs derived_from and round")
            parts = self.derived_from.replace("\\", "/").split("/")
            if self.derived_from.startswith(("/", "\\")) or ":" in self.derived_from or ".." in parts:
                raise ValueError(f"derived_from must be relative to run_root: {self.derived_from!r}")
        elif self.derived_from is not None or self.round is not None:
            raise ValueError(f"direction {self.id!r}: derived_from / round need kind 'hardening' or 'easing'")
        return self


class MaterialRequirement(_AgentFile):
    """What the collection stage should gather for a direction (domain x material type)."""

    direction_id: str = Field(min_length=1)
    domain: str = Field(min_length=1)
    material_type: str = Field(min_length=1)  # e.g. "regulation text", "sales spreadsheet", "API doc"
    notes: str = ""


class DirectionsFile(_AgentFile):
    directions: list[Direction] = Field(min_length=1)
    material_requirements: list[MaterialRequirement] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> DirectionsFile:
        ids = [d.id.casefold() for d in self.directions]  # ids become directory names
        if len(ids) != len(set(ids)):
            raise ValueError("direction ids must be unique (ignoring case)")
        known = {d.id for d in self.directions}
        unknown = sorted({m.direction_id for m in self.material_requirements} - known)
        if unknown:
            raise ValueError(f"material_requirements name unknown directions {unknown}")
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
    failure_class: str | None = None  # for failed items: a short class (e.g. wrong_format, missing_output)


class Grade(_AgentFile):
    verdicts: list[ItemVerdict]
    notes: str = ""

    @model_validator(mode="after")
    def _unique_ids(self) -> Grade:
        ids = [v.id for v in self.verdicts]
        if len(ids) != len(set(ids)):
            raise ValueError("each rubric item must be graded exactly once")
        return self


class InformationBoundary(_AgentFile):
    """Where each fact the student needs comes from (it must come from somewhere)."""

    instruction: list[str] = Field(default_factory=list)  # stated in instruction.md
    workspace: list[str] = Field(default_factory=list)  # discoverable in the workspace
    inferred: list[str] = Field(default_factory=list)  # to be reasoned out from the above
    conversation: list[str] = Field(default_factory=list)  # revealed by the simulated user when asked

    @model_validator(mode="after")
    def _not_empty(self) -> InformationBoundary:
        if not any([self.instruction, self.workspace, self.inferred, self.conversation]):
            raise ValueError("information_boundary is empty: say where the facts the student needs come from")
        return self


class Material(_AgentFile):
    """A workspace file taken as is from real material (not typed out, not generated)."""

    path: str = Field(min_length=1)  # workspace-relative file or directory
    source: str = Field(min_length=1)  # "corpus:<path in corpus.dir>" or where it came from (URL …)


class Generator(_AgentFile):
    script: str = Field(min_length=1)  # relative to the task dir, e.g. generators/make_sales.py
    outputs: list[str] = Field(min_length=1)  # workspace-relative files or directories it writes
    seed: int | None = None
    description: str = ""


class Blueprint(_AgentFile):
    """build's plan, written before materializing the task (task_dir/blueprint.json, local only)."""

    goal: str = Field(min_length=1)
    challenges: list[str] = Field(min_length=1)
    information_boundary: InformationBoundary
    acceptance: dict[str, str]  # rubric item id -> how instruction + workspace make it achievable and checkable
    substrate: str = Field(min_length=1)  # what the task runs on: files, a local API, a database …
    generators: list[Generator] = Field(default_factory=list)
    materials: list[Material] = Field(default_factory=list)
    initial_state_of: str | None = None  # sibling task dir: same rubric and instruction, another initial state
    initial_state_seed: int | None = None

    @model_validator(mode="after")
    def _acceptance_filled(self) -> Blueprint:
        empty = sorted(k for k, v in self.acceptance.items() if not v.strip())
        if empty:
            raise ValueError(f"acceptance is empty for {empty}")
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
        classes = [v.failure_class for v in verdicts if not v.passed and v.failure_class]
        failure_class = None if passed or not classes else max(sorted(set(classes)), key=classes.count)
        merged.append(ItemVerdict(id=item_id, passed=passed, evidence=evidence, failure_class=failure_class))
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
