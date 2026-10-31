"""Harbor-native task validation, declared material provenance and verbatim export."""
from __future__ import annotations
import re
import tomllib
from pathlib import Path
from typing import Any
from trajevo.fsutil import FILE, copy_tree, safe_relative, walk_tree

TASK_NAME = r"^[a-z0-9][a-z0-9-]{1,47}$"

def load_toml(task: Path) -> dict[str, Any]:
    return tomllib.loads((task / "task.toml").read_text(encoding="utf-8-sig"))

def data_sources(task: Path) -> list[dict[str, Any]]:
    rows = (load_toml(task).get("metadata") or {}).get("data_sources", [])
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError("metadata.data_sources must be an array of tables")
    return rows

def layout_problems(task: Path, name: str | None = None) -> list[str]:
    if not re.fullmatch(TASK_NAME, name or task.name):
        return ["task directory name must use lowercase letters, digits and '-' (2-48 characters)"]
    try:
        data = load_toml(task)
    except (OSError, ValueError) as exc:
        return [f"task.toml is missing or invalid: {exc}"]
    problems = []
    if not isinstance(data.get("metadata"), dict):
        problems.append("task.toml needs [metadata] (mode, workdir_name)")
    for f in ("instruction.md", "solution/solve.sh", "tests/test.sh"):
        if not (task / f).is_file() or not (task / f).read_text(encoding="utf-8", errors="replace").strip():
            problems.append(f"{f} is required and must not be empty")
    if not (task / "environment").is_dir():
        problems.append("environment/ is required")
    return problems

def source_problems(task: Path, materials: Path) -> list[str]:
    problems = []
    for i, row in enumerate(data_sources(task)):
        try:
            target = safe_relative(str(row.get("file", "")))
            if not (task / "environment" / target).is_file():
                problems.append(f"data_sources #{i}: file is not in environment/")
            if row.get("material"):
                material = safe_relative(str(row["material"]))
                resolved = (materials / material).resolve()
                if materials.resolve() not in resolved.parents:
                    problems.append(f"data_sources #{i}: material escapes materials/")
                elif not resolved.exists():
                    problems.append(f"data_sources #{i}: material does not exist")
            if row.get("use", "as_is") not in ("as_is", "excerpt", "generated", "reference"):
                problems.append(f"data_sources #{i}: invalid use")
        except ValueError as exc:
            problems.append(f"data_sources #{i}: {exc}")
    return problems

def material_uses(task: Path) -> list[dict[str, Any]]:
    return [{"file": str(r["material"]), "use": r.get("use", "as_is"), "target": "environment/" + str(r["file"])} for r in data_sources(task)
            if r.get("material") and r.get("use", "as_is") in ("as_is", "excerpt")]

def export_task(task: Path, out: Path) -> Path:
    # Snapshot is immutable and already validated. Keep verifier, environment and metadata identical.
    from trajevo.fsutil import remove_tree
    if out.exists():
        remove_tree(out)
    copy_tree(task, out)
    return out
