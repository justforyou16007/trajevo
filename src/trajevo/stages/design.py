"""Design: one designer call per direction writes N rubrics; each becomes a task directory."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from trajevo.schemas import Direction, DirectionsFile, Rubric
from trajevo.stages.common import (
    Context,
    check_model_file,
    gather_logged,
    load_model,
    n_failures,
    run_teacher_isolated,
    safe_id,
)
from trajevo.storage import list_task_dirs, write_json

MAX_AVOID_TITLES = 60


def allocate(directions: list[Direction], budget: int) -> list[tuple[Direction, int]]:
    """Give each direction its target count, highest priority first, until the budget is used."""
    plan = []
    remaining = budget
    for direction in sorted(directions, key=lambda d: (-d.priority, d.id)):
        n = min(direction.target_tasks, remaining)
        if n <= 0:
            break
        plan.append((direction, n))
        remaining -= n
    return plan


def _previous_titles(ctx: Context) -> list[str]:
    titles = []
    for iter_dir in sorted(ctx.config.run_root.glob("iter_*")):
        if iter_dir == ctx.layout.iter_dir:
            continue
        for task_dir in list_task_dirs(iter_dir / "tasks"):
            try:
                titles.append(load_model(task_dir / "rubric.json", Rubric).title)
            except Exception:  # noqa: BLE001 - a broken old task must not block design
                continue
    return titles[-MAX_AVOID_TITLES:]


def _rubric_names(n: int) -> list[str]:
    return [f"rubric_{k}.json" for k in range(1, n + 1)]


def _rubric_check(work: Path, n: int) -> str | None:
    problems = [p for name in _rubric_names(n) if (p := check_model_file(work / name, Rubric))]
    return "; ".join(problems) or None


async def _design_direction(ctx: Context, direction: Direction, n: int, avoid: list[str]) -> list[str]:
    work = ctx.layout.design_dir / safe_id(direction.id)
    work.mkdir(parents=True, exist_ok=True)
    write_json(work / "direction.json", direction.model_dump())
    if _rubric_check(work, n) is not None:
        prompt = ctx.prompt(
            "designer",
            direction_json=json.dumps(direction.model_dump(), ensure_ascii=False, indent=2),
            n=n,
            avoid_titles="\n".join(f"- {t}" for t in avoid) or "(none)",
        )
        await run_teacher_isolated(
            ctx,
            "designer",
            prompt,
            inputs={"direction.json": work / "direction.json"},
            outputs=_rubric_names(n),
            dest=work,
            check=lambda scratch: _rubric_check(scratch, n),
        )
    task_ids = []
    for k, name in enumerate(_rubric_names(n), start=1):
        task_id = safe_id(f"i{ctx.layout.iteration:03d}-{safe_id(direction.id)}-{k}", limit=80)
        task_dir = ctx.layout.task_dir(task_id)
        task_dir.mkdir(parents=True, exist_ok=True)
        if not (task_dir / "rubric.json").exists():
            shutil.copy2(work / name, task_dir / "rubric.json")
            write_json(task_dir / "direction.json", direction.model_dump())
        task_ids.append(task_id)
    return task_ids


async def run(ctx: Context) -> dict[str, Any]:
    directions = load_model(ctx.layout.feedback_dir / "directions.json", DirectionsFile).directions
    plan = allocate(directions, ctx.config.design.max_tasks_per_iter)
    work_dirs = [safe_id(d.id) for d, _ in plan]
    if len(set(work_dirs)) != len(work_dirs):
        raise ValueError(f"direction ids collide after sanitising: {work_dirs}")
    avoid = _previous_titles(ctx)
    results = await gather_logged("design", [_design_direction(ctx, d, n, avoid) for d, n in plan])
    task_ids = [tid for r in results if isinstance(r, list) for tid in r]
    failed = [d.id for (d, _), r in zip(plan, results) if not isinstance(r, list)]
    return {"n_tasks": len(task_ids), "failed_directions": failed, "n_items": len(plan), "n_errors": n_failures(results)}
