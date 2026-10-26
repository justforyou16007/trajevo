"""Grade: rubric judging of every student rollout that was an agent attempt."""

from __future__ import annotations

from typing import Any

from trajevo.stages.common import AGENT_STATUSES, Context, do_grade, gather_logged, n_failures
from trajevo.stages.rollout import STUDENT
from trajevo.stages.validate import is_usable
from trajevo.storage import list_task_dirs, read_json


async def run(ctx: Context) -> dict[str, Any]:
    jobs = []
    for task_dir in list_task_dirs(ctx.layout.tasks_dir):
        if not is_usable(task_dir):
            continue
        for rollout_dir in sorted((task_dir / "rollouts").glob(f"{STUDENT}-*")):
            record_path = rollout_dir / "rollout.json"
            if record_path.exists() and read_json(record_path).get("status") in AGENT_STATUSES:
                jobs.append(do_grade(ctx, task_dir, rollout_dir))
    results = await gather_logged("grade", jobs)
    outcomes = [r for r in results if r is not None and not isinstance(r, BaseException)]
    return {
        "n_graded": len(outcomes),
        "n_passed": sum(o.passed for o in outcomes),
        "n_items": len(jobs),
        "n_errors": n_failures(results),
    }
