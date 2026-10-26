"""Feedback: diagnostic eval outputs -> category-level directions.

Only the diagnostic split is ever copied into the feedback agent's directory; held-out
results live outside run_root altogether.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from trajevo.schemas import DirectionsFile
from trajevo.stages.common import Context, check_model_file, load_model, run_teacher_isolated
from trajevo.storage import list_task_dirs

_TASK_FILES = ("instruction.md", "rubric.json")
_ROLLOUT_FILES = ("transcript.md", "grade.json", "outcome.json")
MAX_DIRECTIONS = 8
MAX_TASKS_PER_DIRECTION = 6


def _copy_diagnostic(src_root: Path, dst_root: Path) -> int:
    """Copy grading-relevant files only (no workspaces, no gateway logs)."""
    copied = 0
    if dst_root.exists():
        shutil.rmtree(dst_root)
    for task_dir in list_task_dirs(src_root):
        target = dst_root / task_dir.name
        target.mkdir(parents=True)
        for name in _TASK_FILES:
            if (task_dir / name).exists():
                shutil.copy2(task_dir / name, target / name)
        for rollout in sorted((task_dir / "rollouts").glob("*")):
            out = target / "rollouts" / rollout.name
            out.mkdir(parents=True)
            for name in _ROLLOUT_FILES:
                if (rollout / name).exists():
                    shutil.copy2(rollout / name, out / name)
        copied += 1
    return copied


def _summary(path: Path, source: str) -> dict[str, Any]:
    directions = load_model(path, DirectionsFile).directions
    return {"source": source, "n_directions": len(directions), "n_items": 1, "n_errors": 0}


async def run(ctx: Context) -> dict[str, Any]:
    out_dir = ctx.layout.feedback_dir
    out = out_dir / "directions.json"
    if check_model_file(out, DirectionsFile) is None:
        return _summary(out, "existing")

    diagnostic = ctx.layout.eval_dir / "diagnostic"
    has_diagnostic = bool(list_task_dirs(diagnostic))
    seeds = ctx.config.seed_directions
    if seeds is not None and (ctx.layout.iteration == 0 or not has_diagnostic):
        problem = check_model_file(seeds, DirectionsFile)
        if problem:
            raise ValueError(f"seed_directions: {problem}")
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(seeds, out)
        return _summary(out, "seed")
    if not has_diagnostic:
        raise RuntimeError("no diagnostic eval results and no seed_directions configured")

    inputs_dir = out_dir / "input"
    n_tasks = _copy_diagnostic(diagnostic, inputs_dir / "diagnostic")
    previous = ctx.layout.previous()
    difficulty = previous.curate_dir / "difficulty.json" if previous else None
    if difficulty is not None and difficulty.exists():
        shutil.copy2(difficulty, inputs_dir / "difficulty.json")
    prompt = ctx.prompt(
        "feedback", max_directions=MAX_DIRECTIONS, max_tasks_per_direction=MAX_TASKS_PER_DIRECTION
    )
    await run_teacher_isolated(
        ctx,
        "feedback",
        prompt,
        inputs={"input": inputs_dir},
        outputs=["directions.json"],
        dest=out_dir,
        check=lambda work: check_model_file(work / "directions.json", DirectionsFile),
    )
    return {**_summary(out, "feedback"), "diagnostic_tasks": n_tasks}
