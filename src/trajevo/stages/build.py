"""Build: the env builder turns each rubric into instruction.md + workspace/ (+ setup.sh).

The builder works in a scratch dir that only holds rubric.json and direction.json; only
instruction.md, workspace/ and setup.sh are copied back, so it can neither change the
rubric nor forge pipeline state such as status.json.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from trajevo.stages.common import Context, gather_logged, n_failures, run_teacher_isolated
from trajevo.storage import list_task_dirs, read_json, write_json

OUTPUTS = ["instruction.md", "workspace"]
OPTIONAL_OUTPUTS = ("setup.sh",)


def build_problem(work: Path) -> str | None:
    instruction = work / "instruction.md"
    if not instruction.exists() or not instruction.read_text(encoding="utf-8").strip():
        return "instruction.md is missing or empty"
    if not (work / "workspace").is_dir():
        return "workspace/ directory is missing"
    return None


def is_built(task_dir: Path) -> bool:
    status = task_dir / "build.json"
    return status.exists() and read_json(status).get("ok") is True


async def _build(ctx: Context, task_dir: Path) -> bool:
    if is_built(task_dir):
        return True
    for name in [*OUTPUTS, *OPTIONAL_OUTPUTS]:  # leftovers of an earlier failed build
        path = task_dir / name
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    try:
        await run_teacher_isolated(
            ctx,
            "env_builder",
            ctx.prompt("env_builder"),
            inputs={"rubric.json": task_dir / "rubric.json", "direction.json": task_dir / "direction.json"},
            outputs=OUTPUTS,
            optional_outputs=OPTIONAL_OUTPUTS,
            dest=task_dir,
            check=build_problem,
        )
    except Exception as exc:
        write_json(task_dir / "build.json", {"ok": False, "error": str(exc)})
        raise
    write_json(task_dir / "build.json", {"ok": True})
    return True


async def run(ctx: Context) -> dict[str, Any]:
    task_dirs = list_task_dirs(ctx.layout.tasks_dir)
    results = await gather_logged("build", [_build(ctx, t) for t in task_dirs])
    built = sum(r is True for r in results)
    return {
        "n_tasks": len(task_dirs),
        "n_built": built,
        "n_failed": len(task_dirs) - built,
        "n_items": len(task_dirs),
        "n_errors": n_failures(results),
    }
