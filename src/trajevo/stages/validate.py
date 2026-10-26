"""Validate: programmatic checks, leakage filter, validator agent, and strong-model solvability."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from trajevo.leakage import LeakageIndex, task_text
from trajevo.schemas import Rubric, Validation
from trajevo.stages.build import is_built
from trajevo.stages.common import (
    AGENT_STATUSES,
    RETRYABLE,
    STATUS_ABANDONED,
    Context,
    StageError,
    check_model_file,
    gather_logged,
    load_model,
    make_rollout_id,
    n_failures,
    rollout_and_grade,
    run_teacher_isolated,
)
from trajevo.storage import list_task_dirs, read_json, write_json

STRONG = "strong"


class InfraError(RuntimeError):
    """Solvability could not be measured; no verdict is stored so the task is retried."""


def build_eval_index(ctx: Context) -> LeakageIndex:
    """Every eval task (both splits). Used in code only, never shown to agents."""
    tasks = []
    for split, root in (("diagnostic", ctx.config.eval.diagnostic_dir), ("heldout", ctx.config.eval.heldout_dir)):
        if root is not None:
            tasks.extend((f"{split}/{t.name}", t) for t in list_task_dirs(root))
    cfg = ctx.config.leakage
    return LeakageIndex.from_task_dirs(tasks, cfg.ngram, cfg.min_shared_file_bytes)


def load_status(task_dir: Path) -> dict[str, Any] | None:
    path = task_dir / "status.json"
    return read_json(path) if path.exists() else None


def is_usable(task_dir: Path) -> bool:
    status = load_status(task_dir)
    return bool(status and status.get("valid") and status.get("solvable"))


def _static_problems(ctx: Context, task_dir: Path, index: LeakageIndex) -> tuple[list[str], dict[str, Any]]:
    if not is_built(task_dir):
        return ["task was not built"], {}
    problems = []
    rubric_problem = check_model_file(task_dir / "rubric.json", Rubric)
    if rubric_problem:
        problems.append(rubric_problem)
    score, closest = index.closest(task_text(task_dir, include_workspace=True))
    shared = index.shared_files(task_dir / "workspace")
    # status.json lives under run_root: never name held-out tasks or files there.
    closest = _redact(closest)
    shared = [_redact(s) or "" for s in shared]
    leakage = {"max_containment": score, "closest": closest, "shared_files": shared}
    if score > ctx.config.leakage.max_containment:
        problems.append(f"too similar to eval task {closest} (containment {score})")
    if shared:
        problems.append(f"workspace reuses eval files: {shared[:3]}")
    return problems, leakage


def _redact(name: str | None) -> str | None:
    if name is None:
        return None
    if "heldout/" in name:
        prefix = name.split("heldout/")[0]
        return f"{prefix}heldout/<redacted>"
    return name


async def _run_validator(ctx: Context, task_dir: Path) -> Validation:
    if check_model_file(task_dir / "validation.json", Validation) is None:
        return load_model(task_dir / "validation.json", Validation)  # cached across infra retries
    await run_teacher_isolated(
        ctx,
        "validator",
        ctx.prompt("validator"),
        inputs={
            "workspace": task_dir / "workspace",
            "rubric.json": task_dir / "rubric.json",
            "instruction.md": task_dir / "instruction.md",
        },
        outputs=["validation.json"],
        dest=task_dir,
        check=lambda work: check_model_file(work / "validation.json", Validation),
    )
    return load_model(task_dir / "validation.json", Validation)


async def _solvability(ctx: Context, task_dir: Path) -> dict[str, Any]:
    attempts = [
        rollout_and_grade(
            ctx,
            task_dir,
            STRONG,
            make_rollout_id(ctx, task_dir.name, STRONG, i),
            task_dir / "rollouts" / f"{STRONG}-{i}",
        )
        for i in range(ctx.config.rollout.k_strong)
    ]
    gathered = await asyncio.gather(*attempts, return_exceptions=True)
    errors = [r for r in gathered if isinstance(r, BaseException)]
    if errors:
        raise errors[0]  # judge failures: no verdict is stored, the task is retried
    results = [r for r in gathered if not isinstance(r, BaseException)]
    statuses = [record.get("status") for record, _ in results]
    if any(s in RETRYABLE for s in statuses):
        raise InfraError(f"strong attempts did not all run: {statuses}")
    graded = [(r, o) for r, o in results if r.get("status") in AGENT_STATUSES and o is not None]
    if not graded:
        reasons = sorted({str(r.get("abandoned_reason")) for r, _ in results if r.get("status") == STATUS_ABANDONED})
        return {"n": 0, "passes": 0, "abandoned": reasons}
    return {"n": len(graded), "passes": sum(o.passed for _, o in graded), "statuses": statuses}


async def _validate(ctx: Context, task_dir: Path, index: LeakageIndex) -> dict[str, Any]:
    existing = load_status(task_dir)
    if existing is not None:
        return existing
    problems, leakage = _static_problems(ctx, task_dir, index)
    status: dict[str, Any] = {"valid": False, "solvable": False, "leakage": leakage}
    if not problems:
        validation = await _run_validator(ctx, task_dir)
        if not validation.ok:
            problems.extend(validation.reasons or ["validator rejected the task"])
    if problems:
        status["reasons"] = problems
    else:
        strong = await _solvability(ctx, task_dir)
        if strong.get("abandoned") is not None:
            status["reasons"] = [f"no strong attempt could run after retries: {strong['abandoned']}"]
        else:
            status.update({"valid": True, "solvable": strong["passes"] > 0, "strong": strong})
            if not status["solvable"]:
                status["reasons"] = [f"strong model passed 0/{strong['n']} attempts"]
    write_json(task_dir / "status.json", status)
    return status


def _strong_records(task_dirs: list[Path]) -> list[dict[str, Any]]:
    records = []
    for task_dir in task_dirs:
        for path in (task_dir / "rollouts").glob(f"{STRONG}-*/rollout.json"):
            records.append(read_json(path))
    return records


async def run(ctx: Context) -> dict[str, Any]:
    index = build_eval_index(ctx)
    task_dirs = list_task_dirs(ctx.layout.tasks_dir)
    results = await gather_logged("validate", [_validate(ctx, t, index) for t in task_dirs])
    statuses = [r for r in results if isinstance(r, dict)]
    infra = sum(isinstance(r, InfraError) for r in results)
    if task_dirs and infra / len(task_dirs) > ctx.config.max_error_ratio:
        raise StageError(
            f"validate: solvability of {infra}/{len(task_dirs)} tasks could not be measured "
            f"(strong endpoint or judge unavailable?); rollouts: "
            f"{sorted({str(r.get('status')) for r in _strong_records(task_dirs)})}"
        )
    return {
        "n_tasks": len(task_dirs),
        "n_valid": sum(bool(s.get("valid")) for s in statuses),
        "n_usable": sum(bool(s.get("valid") and s.get("solvable")) for s in statuses),
        "n_items": len(task_dirs),
        "n_errors": n_failures(results),
    }
