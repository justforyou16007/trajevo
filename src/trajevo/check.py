"""Schema gates (``trajevo check``): machine verdicts with structured reasons.

Every check returns a list of problems (empty = ok), so a caller can retry an agent with
the exact reasons. ``outcome`` is the one place where pass/fail is computed.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ValidationError

from trajevo.config import DEFAULT_HARNESS_FILES
from trajevo.schemas import (
    Direction,
    DirectionsFile,
    Grade,
    Outcome,
    Rubric,
    Selection,
    Validation,
    compute_outcome,
    majority_grade,
)
from trajevo.storage import find_named, find_symlinks, read_json, write_json

SKILL_DOC = "SKILL.md"
SKILL_SCRIPTS = "scripts"
SKILL_META = "_meta.json"  # library bookkeeping (staging / review), not part of the skill


def _model_problems(path: Path, model: type[BaseModel]) -> list[str]:
    if path.is_symlink():
        return [f"{path.name} must be a regular file, not a symlink"]
    if not path.is_file():
        return [f"{path.name} was not written"]
    try:
        model.model_validate(read_json(path))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{path.name} is not valid JSON: {exc}"]
    except ValidationError as exc:
        return [f"{path.name}: {'.'.join(str(p) for p in err['loc']) or '<root>'}: {err['msg']}" for err in exc.errors()]
    return []


def check_directions(path: Path) -> list[str]:
    return _model_problems(path, DirectionsFile)


def check_rubric(path: Path) -> list[str]:
    return _model_problems(path, Rubric)


def check_validation(path: Path) -> list[str]:
    return _model_problems(path, Validation)


def check_grade(path: Path, rubric_path: Path) -> list[str]:
    problems = _model_problems(path, Grade) or _model_problems(rubric_path, Rubric)
    if problems:
        return problems
    graded = {v.id for v in Grade.model_validate(read_json(path)).verdicts}
    expected = [i.id for i in Rubric.model_validate(read_json(rubric_path)).items]
    missing = [i for i in expected if i not in graded]
    extra = sorted(graded - set(expected))
    out = []
    if missing:
        out.append(f"{path.name} is missing verdicts for {missing}")
    if extra:
        out.append(f"{path.name} grades unknown items {extra}")
    return out


def outcome_from_files(rubric_path: Path, grade_paths: list[Path], pass_threshold: float) -> tuple[Outcome | None, list[str]]:
    """Majority over the judges' grades, then the deterministic pass rule."""
    problems = [p for g in grade_paths for p in check_grade(g, rubric_path)]
    if not grade_paths:
        problems.append("no grade files")
    if problems:
        return None, problems
    rubric = Rubric.model_validate(read_json(rubric_path))
    grade = majority_grade([Grade.model_validate(read_json(g)) for g in grade_paths])
    return compute_outcome(rubric, grade, pass_threshold), []


def check_selection(path: Path, iter_dir: Path) -> list[str]:
    problems = _model_problems(path, Selection)
    if problems:
        return problems
    out, seen = [], set()
    for n, item in enumerate(Selection.model_validate(read_json(path)).items):
        for label, rel in (("task_dir", item.task_dir), ("rollout_dir", item.rollout_dir)):
            if not (iter_dir / rel).is_dir():
                out.append(f"items[{n}].{label}: {rel} does not exist")
        key = (iter_dir / item.rollout_dir).resolve()
        if key in seen:
            out.append(f"items[{n}]: {item.rollout_dir} is selected more than once")
        seen.add(key)
    return out


def check_task(task_dir: Path, harness_files: Iterable[str] = DEFAULT_HARNESS_FILES) -> list[str]:
    """A built task: instruction, workspace, valid rubric and direction, user_sim.md exactly
    when the direction asks for a conversation, and no harness instruction/config files in
    the workspace."""
    problems = []
    instruction = task_dir / "instruction.md"
    if not instruction.is_file() or not instruction.read_text(encoding="utf-8", errors="replace").strip():
        problems.append("instruction.md is missing or empty")
    if not (task_dir / "workspace").is_dir():
        problems.append("workspace/ is missing")
    else:
        found = find_named(task_dir / "workspace", harness_files)
        if found:
            problems.append(f"workspace contains harness instruction/config files (a session would load them): {found[:5]}")
    problems += check_rubric(task_dir / "rubric.json")
    direction_problems = _model_problems(task_dir / "direction.json", Direction)
    problems += direction_problems
    if not direction_problems:
        conversation = Direction.model_validate(read_json(task_dir / "direction.json")).conversation
        has_sim = (task_dir / "user_sim.md").is_file()
        if conversation and not has_sim:
            problems.append("direction asks for a conversation but user_sim.md is missing")
        if has_sim and not conversation:
            problems.append("user_sim.md exists but the direction is not a conversation")
    return problems


def _frontmatter(text: str) -> dict[str, Any] | None:
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    try:
        data = yaml.safe_load(text[3:end])
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def check_skill(skill_dir: Path, max_bytes: int | None = None) -> list[str]:
    """A skill is a directory: SKILL.md (frontmatter name + description) and optional scripts/."""
    if not skill_dir.is_dir() or skill_dir.is_symlink():
        return [f"{skill_dir.name} is not a directory"]
    problems = []
    doc = skill_dir / SKILL_DOC
    if not doc.is_file():
        problems.append(f"{skill_dir.name}: {SKILL_DOC} is missing")
    else:
        meta = _frontmatter(doc.read_text(encoding="utf-8", errors="replace"))
        if not meta or not meta.get("name") or not meta.get("description"):
            problems.append(f"{skill_dir.name}: {SKILL_DOC} needs YAML frontmatter with name and description")
    unexpected = [p.name for p in skill_dir.iterdir() if p.name not in (SKILL_DOC, SKILL_SCRIPTS, SKILL_META)]
    if unexpected:
        problems.append(f"{skill_dir.name}: only {SKILL_DOC} and {SKILL_SCRIPTS}/ are allowed, found {sorted(unexpected)}")
    links = find_symlinks(skill_dir)
    if links:
        problems.append(f"{skill_dir.name}: symlinks are not allowed: {links[:5]}")
    if max_bytes is not None:
        size = sum(p.stat().st_size for p in skill_dir.rglob("*") if p.is_file())
        if size > max_bytes:
            problems.append(f"{skill_dir.name}: {size} bytes exceeds the limit of {max_bytes}")
    return problems


# --- spawn output checks: "<kind>:<relative path>[@<relative rubric>]" -----------------

Checker = Callable[[Path], list[str]]


def parse_output_check(spec: str) -> Checker:
    """Build a checker run against an agent's scratch directory, e.g. ``rubric:rubric_1.json``,
    ``grade:grade.json@rubric.json``, ``directions:directions.json``, ``skill:skills_new/x``,
    ``exists:instruction.md``."""
    kind, _, target = spec.partition(":")
    if not target:
        raise ValueError(f"bad check {spec!r}: expected <kind>:<path>")
    path, _, extra = target.partition("@")
    simple = {"directions": check_directions, "rubric": check_rubric, "validation": check_validation}
    if kind in simple:
        return lambda root: simple[kind](root / path)
    if kind == "grade":
        if not extra:
            raise ValueError("grade check needs <grade>@<rubric>")
        return lambda root: check_grade(root / path, root / extra)
    if kind == "skill":
        return lambda root: check_skill(root / path)
    if kind == "exists":
        return lambda root: [] if (root / path).exists() else [f"{path} was not written"]
    raise ValueError(f"unknown check kind {kind!r}")


def write_outcome(out: Path, outcome: Outcome) -> None:
    write_json(out, outcome.model_dump())
