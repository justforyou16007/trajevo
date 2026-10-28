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

from trajevo.config import DEFAULT_HARNESS_FILES, BuildConfig, LineageConfig
from trajevo.schemas import (
    Blueprint,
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
from trajevo.storage import (
    FILE,
    file_digest,
    find_named,
    find_symlinks,
    read_json,
    safe_relative,
    tree_digest,
    walk_tree,
    write_json,
)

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


def _direction(path: Path) -> dict[str, Any]:
    """A task's direction.json for lineage purposes; unreadable ones raise ValueError."""
    try:
        data = read_json(path)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: not a JSON object")
    return data


def _key(task_rel: str) -> str:
    return task_rel.casefold()  # Windows paths compare case-insensitively


def _lineage(run_root: Path, task_rel: str) -> tuple[str, int]:
    """(root task of a derivation chain, depth of ``task_rel`` in it): an original task is
    its own root at depth 0."""
    seen: set[str] = set()
    current = task_rel
    while _key(current) not in seen:
        seen.add(_key(current))
        path = run_root / current / "direction.json"
        if not path.is_file():
            break
        parent = _direction(path).get("derived_from")
        if not parent:
            break
        current = parent
    depth_file = run_root / task_rel / "direction.json"
    depth = (_direction(depth_file).get("round") or 0) if depth_file.is_file() else 0
    return current, depth


def _produced_data(task: Path, strong_harnesses: Iterable[str] = ("strong",)) -> bool:
    """A derived task counts as done once a student attempt of it ran (one that failed to
    build or validate never locks its source)."""
    for session in task.glob("rollouts/*/session.json"):
        try:
            if read_json(session).get("harness") not in set(strong_harnesses):
                return True
        except (OSError, ValueError):
            continue
    return False


def _derived_targets(run_root: Path, skip_iter: str | None) -> dict[str, list[str]]:
    """source task (case-folded) -> tasks derived from it that produced data, outside
    ``skip_iter`` (the iteration being checked: re-running its gate must not fail on its
    own designs)."""
    out: dict[str, list[str]] = {}
    for path in sorted(run_root.glob("iter_*/tasks/*/direction.json")):
        rel = path.parent.relative_to(run_root).as_posix()
        if skip_iter and rel.split("/")[0] == skip_iter:
            continue
        parent = _direction(path).get("derived_from")
        if parent and _produced_data(path.parent):
            out.setdefault(_key(parent), []).append(rel)
    return out


def check_directions(path: Path, run_root: Path | None = None,
                     lineage: LineageConfig = LineageConfig()) -> list[str]:
    """Schema, the round limit, and (with ``run_root``) each derived direction's lineage: the
    source task exists and is a base task (not an initial-state variant), this is its next
    round, no earlier derivation from it produced data yet, and its chain is below
    ``lineage.max_rounds``."""
    problems = _model_problems(path, DirectionsFile)
    if problems:
        return problems
    derived = [d for d in DirectionsFile.model_validate(read_json(path)).directions if d.kind != "new_capability"]
    for d in derived:
        if d.round > lineage.max_rounds:  # type: ignore[operator]
            problems.append(f"{d.id}: round {d.round} exceeds lineage.max_rounds={lineage.max_rounds}; "
                            f"retire the lineage instead")
    sources = [_key(d.derived_from) for d in derived]  # type: ignore[arg-type]
    twice = sorted({d.derived_from for d in derived if sources.count(_key(d.derived_from)) > 1})  # type: ignore[arg-type]
    if twice:
        problems.append(f"several directions derive from the same task {twice}; derive once per task and round")
    if run_root is None:
        return problems
    here = path.resolve().parent.parent.name if path.resolve().parent.name == "feedback" else None
    try:
        already = _derived_targets(run_root, here)
        for d in derived:
            problems += _derived_problems(run_root, d, already)
    except ValueError as exc:
        problems.append(f"an earlier task's direction.json cannot be read: {exc}")
    return problems


def _derived_problems(run_root: Path, d: Direction, already: dict[str, list[str]]) -> list[str]:
    source = run_root / d.derived_from  # type: ignore[operator]
    if not (source / "direction.json").is_file() or not (source / "rubric.json").is_file():
        return [f"{d.id}: derived_from {d.derived_from!r} is not a task under run_root"]
    if (source / "blueprint.json").is_file():
        base = read_json(source / "blueprint.json").get("initial_state_of")
        if base:
            return [f"{d.id}: {d.derived_from} is an initial-state variant; derive from its base task {base}"]
    problems = []
    root, depth = _lineage(run_root, d.derived_from)  # type: ignore[arg-type]
    if d.round != depth + 1:
        problems.append(f"{d.id}: {d.derived_from} is at round {depth} of its lineage, so this must be round "
                        f"{depth + 1}, not {d.round}")
    done = already.get(_key(d.derived_from))  # type: ignore[arg-type]
    if done:
        problems.append(f"{d.id}: {d.derived_from} was already derived into {done[:3]}; "
                        f"derive from the newest task of the lineage (root {root})")
    return problems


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


def _within(rel: str, outputs: list[str]) -> bool:
    return any(rel == o or rel.startswith(o + "/") for o in outputs)


def _out_path(value: str) -> str:
    """A workspace-relative output / material path; a trailing slash marks a directory."""
    return safe_relative(value.rstrip("/\\"))


GENERATORS_DIR = "generators"
CORPUS_PREFIX = "corpus:"


def check_blueprint(task_root: Path, build: BuildConfig = BuildConfig(), corpus_dir: Path | None = None) -> list[str]:
    """``blueprint.json`` of a task: valid, one acceptance entry per rubric item, generator
    scripts present under ``generators/``, and every workspace file above
    ``build.inline_limit_bytes`` either written by a listed generator or declared as real
    material (``materials``; a ``corpus:`` source must be byte-identical to that corpus file).
    Git metadata is written by git, not typed out, so it does not count."""
    path = task_root / "blueprint.json"
    problems = _model_problems(path, Blueprint)
    if problems:
        return problems
    blueprint = Blueprint.model_validate(read_json(path))
    conversation = False
    if not _model_problems(task_root / "direction.json", Direction):
        conversation = Direction.model_validate(read_json(task_root / "direction.json")).conversation
    if conversation and not blueprint.information_boundary.conversation:
        problems.append("blueprint.information_boundary.conversation is empty for a conversation task")
    if not check_rubric(task_root / "rubric.json"):
        ids = {i.id for i in Rubric.model_validate(read_json(task_root / "rubric.json")).items}
        missing, extra = sorted(ids - set(blueprint.acceptance)), sorted(set(blueprint.acceptance) - ids)
        if missing:
            problems.append(f"blueprint.acceptance misses rubric items {missing}")
        if extra:
            problems.append(f"blueprint.acceptance names unknown rubric items {extra}")
    covered: list[str] = []
    for n, gen in enumerate(blueprint.generators):
        try:
            script = safe_relative(gen.script)
            outputs = [_out_path(o) for o in gen.outputs]
        except ValueError as exc:
            problems.append(f"blueprint.generators[{n}]: {exc}")
            continue
        if not script.startswith(GENERATORS_DIR + "/"):
            problems.append(f"blueprint.generators[{n}]: the script must live under {GENERATORS_DIR}/, not {script}")
        elif not (task_root / script).is_file():
            problems.append(f"blueprint.generators[{n}]: {script} does not exist")
        covered += outputs
    for n, material in enumerate(blueprint.materials):
        try:
            rel = _out_path(material.path)
        except ValueError as exc:
            problems.append(f"blueprint.materials[{n}]: {exc}")
            continue
        covered.append(rel)
        if material.source.startswith(CORPUS_PREFIX) and corpus_dir is not None:
            source, copy = corpus_dir / material.source[len(CORPUS_PREFIX):], task_root / "workspace" / rel
            if not source.is_file() or not copy.is_file() or file_digest(source) != file_digest(copy):
                problems.append(f"blueprint.materials[{n}]: workspace/{rel} is not a copy of {material.source}")
    large = [rel for rel, p, kind in walk_tree(task_root / "workspace")
             if kind == FILE and p.stat().st_size > build.inline_limit_bytes and not _within(rel, covered)
             and ".git" not in rel.split("/")[:-1]]
    if large:
        problems.append(f"workspace files over {build.inline_limit_bytes} bytes are neither written by a blueprint "
                        f"generator nor declared as materials (write a generator instead of typing data out): {large[:5]}")
    return problems


def _variant_problems(task_dir: Path) -> list[str]:
    """Another initial state of a base task: same rubric, instruction, direction (and
    user_sim.md), a workspace different from the base and from every other variant, and a
    seed of its own."""
    blueprint = Blueprint.model_validate(read_json(task_dir / "blueprint.json"))
    base_name = blueprint.initial_state_of
    if base_name is None:
        return []
    base = task_dir.parent / base_name
    if "/" in base_name or "\\" in base_name or base == task_dir or not (base / "blueprint.json").is_file():
        return [f"blueprint.initial_state_of {base_name!r} is not a sibling task"]
    if Blueprint.model_validate(read_json(base / "blueprint.json")).initial_state_of is not None:
        return [f"blueprint.initial_state_of {base_name!r} is itself a variant; name the base task"]
    differ = [n for n in ("rubric.json", "instruction.md", "direction.json", "user_sim.md")
              if file_digest(task_dir / n) != file_digest(base / n)]
    if differ:
        return [f"an initial-state variant must share {differ} with {base_name} (copy them, do not rewrite)"]
    if blueprint.initial_state_seed is None:
        return ["an initial-state variant needs initial_state_seed"]
    mine = tree_digest(task_dir / "workspace")
    if mine == tree_digest(base / "workspace"):
        return [f"the workspace is identical to {base_name}'s: a variant needs another initial state"]
    for sibling in sorted(p for p in task_dir.parent.iterdir() if p != task_dir and (p / "blueprint.json").is_file()):
        other = Blueprint.model_validate(read_json(sibling / "blueprint.json"))
        if other.initial_state_of != base_name:
            continue
        if other.initial_state_seed == blueprint.initial_state_seed:
            return [f"{sibling.name} already uses initial_state_seed {blueprint.initial_state_seed}"]
        if tree_digest(sibling / "workspace") == mine:
            return [f"the workspace is identical to {sibling.name}'s"]
    return []


def check_task(task_dir: Path, harness_files: Iterable[str] = DEFAULT_HARNESS_FILES,
               build: BuildConfig = BuildConfig(), corpus_dir: Path | None = None) -> list[str]:
    """A built task: instruction, workspace, valid rubric and direction, user_sim.md exactly
    when the direction asks for a conversation, no harness instruction/config files in the
    workspace, and (``build.require_blueprint``) a valid blueprint."""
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
    if build.require_blueprint or (task_dir / "blueprint.json").exists():
        blueprint_problems = check_blueprint(task_dir, build, corpus_dir)
        problems += blueprint_problems
        if not blueprint_problems:
            problems += _variant_problems(task_dir)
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


def parse_output_check(spec: str, config: Any = None) -> Checker:
    """Build a checker run against an agent's scratch directory, e.g. ``rubric:rubric_1.json``,
    ``grade:grade.json@rubric.json``, ``directions:directions.json``, ``skill:skills_new/x``,
    ``blueprint:blueprint.json`` (its directory is the task root), ``exists:instruction.md``.
    ``config`` (a trajevo Config) adds its limits and the hardening lineage check."""
    kind, _, target = spec.partition(":")
    if not target:
        raise ValueError(f"bad check {spec!r}: expected <kind>:<path>")
    path, _, extra = target.partition("@")
    if kind == "directions" and config is not None:
        return lambda root: check_directions(root / path, config.run_root, config.lineage)
    if kind == "blueprint":
        build = config.build if config is not None else BuildConfig()
        corpus = config.corpus.dir if config is not None else None
        return lambda root: check_blueprint((root / path).parent, build, corpus)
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
