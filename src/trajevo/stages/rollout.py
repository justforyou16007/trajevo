"""Rollout: k student attempts per usable task (trajectories captured by the gateway)."""

from __future__ import annotations

from typing import Any

from trajevo.stages.common import (
    RETRYABLE,
    Context,
    check_infra_ratio,
    do_rollout,
    gather_logged,
    make_rollout_id,
    n_failures,
)
from trajevo.stages.validate import is_usable
from trajevo.storage import list_task_dirs

STUDENT = "student"


async def run(ctx: Context) -> dict[str, Any]:
    tasks = [t for t in list_task_dirs(ctx.layout.tasks_dir) if is_usable(t)]
    jobs = [
        do_rollout(
            ctx,
            task_dir,
            STUDENT,
            make_rollout_id(ctx, task_dir.name, STUDENT, i),
            task_dir / "rollouts" / f"{STUDENT}-{i}",
        )
        for task_dir in tasks
        for i in range(ctx.config.rollout.k_student)
    ]
    results = await gather_logged("rollout", jobs)
    records = [r for r in results if isinstance(r, dict)]
    check_infra_ratio(ctx, "rollout", records)
    by_status: dict[str, int] = {}
    for record in records:
        by_status[record.get("status", "?")] = by_status.get(record.get("status", "?"), 0) + 1
    retryable = sum(n for status, n in by_status.items() if status in RETRYABLE)
    return {
        "n_tasks": len(tasks),
        "n_rollouts": len(jobs),
        "by_status": by_status,
        "n_items": len(jobs),
        "n_errors": n_failures(results) + retryable,
    }
