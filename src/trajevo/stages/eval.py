"""Eval: run the current student on the diagnostic and held-out sets.

This is the first stage of an iteration: iteration N measures the student that iteration N-1
trained. Diagnostic results go to ``run_root/iter_N/eval/diagnostic`` (the feedback teacher
reads them). Held-out rollouts, transcripts and grades go to ``eval.heldout_runs`` outside
run_root; only aggregate numbers are written to ``report.json``.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

from trajevo.stages.common import (
    AGENT_STATUSES,
    RETRYABLE,
    Context,
    StageError,
    check_infra_ratio,
    gather_logged,
    make_rollout_id,
    n_failures,
    rollout_and_grade,
)
from trajevo.stages.rollout import STUDENT
from trajevo.storage import list_task_dirs, read_json, write_json

SPLITS = ("diagnostic", "heldout")


def _split_dirs(ctx: Context) -> dict[str, tuple[Path, Path]]:
    """split -> (task source dir, output dir)."""
    cfg = ctx.config.eval
    out: dict[str, tuple[Path, Path]] = {}
    if cfg.diagnostic_dir is not None:
        out["diagnostic"] = (cfg.diagnostic_dir, ctx.layout.eval_dir / "diagnostic")
    heldout_runs = cfg.heldout_runs
    if cfg.heldout_dir is not None and heldout_runs is not None:
        out["heldout"] = (cfg.heldout_dir, heldout_runs / f"iter_{ctx.layout.iteration:03d}")
    return out


async def _eval_task(ctx: Context, split: str, task_dir: Path, out_root: Path) -> list[dict[str, Any]]:
    out_dir = out_root / task_dir.name
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("instruction.md", "rubric.json"):
        shutil.copy2(task_dir / name, out_dir / name)
    results = []
    for i in range(ctx.config.eval.k):
        rid = make_rollout_id(ctx, f"{split}-{task_dir.name}", "eval", i)
        record, outcome = await rollout_and_grade(
            ctx, task_dir, STUDENT, rid, out_dir / "rollouts" / f"{STUDENT}-{i}"
        )
        results.append(
            {
                "status": record.get("status"),
                "attempt": record.get("status") in AGENT_STATUSES,
                "passed": bool(outcome and outcome.passed),
                "score": outcome.score if outcome else 0.0,
            }
        )
    return results


def _aggregate(tasks: list[str], results: list[Any], k: int) -> dict[str, Any]:
    """Errors are retryable failures (re-run next time); abandoned attempts are only excluded."""
    ok = [r for r in results if isinstance(r, list)]
    attempts = [a for task in ok for a in task if a["attempt"]]
    by_status: dict[str, int] = {}
    for a in (a for task in ok for a in task):
        by_status[str(a["status"])] = by_status.get(str(a["status"]), 0) + 1
    retryable = sum(1 for task in ok for a in task if a["status"] in RETRYABLE)
    summary: dict[str, Any] = {
        "tasks": tasks,
        "n_tasks": len(tasks),
        "n_attempts": len(attempts),
        "by_status": by_status,
        "n_errors": n_failures(results) * k + retryable,
        "n_excluded": sum(1 for task in ok for a in task if not a["attempt"] and a["status"] not in RETRYABLE),
        "pass_rate": None,
        "mean_score": None,
    }
    if attempts:
        summary["pass_rate"] = round(sum(a["passed"] for a in attempts) / len(attempts), 4)
        summary["mean_score"] = round(sum(a["score"] for a in attempts) / len(attempts), 4)
    return summary


async def served_models(ctx: Context) -> list[str] | None:
    """Model ids the student endpoint reports, so a report shows which checkpoint answered."""
    endpoint = ctx.config.endpoints[ctx.config.harnesses[STUDENT].endpoint]
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get(f"{endpoint.upstream.rstrip('/')}/v1/models") as resp:
                body = await resp.json(content_type=None)
        return sorted(str(m.get("id")) for m in body.get("data", []))
    except (ClientError, asyncio.TimeoutError, ValueError, AttributeError):
        return None


def _previous_report(ctx: Context) -> dict[str, Any] | None:
    previous = ctx.layout.previous()
    if previous is None:
        return None
    path = previous.eval_dir / "report.json"
    return read_json(path) if path.exists() else None


async def run(ctx: Context) -> dict[str, Any]:
    splits = _split_dirs(ctx)
    if not splits:
        return {"skipped": True, "reason": "no eval sets configured", "n_items": 0, "n_errors": 0}
    report: dict[str, Any] = {
        "iteration": ctx.layout.iteration,
        "student_model": ctx.config.endpoints[ctx.config.harnesses[STUDENT].endpoint].model,
        "served_models": await served_models(ctx),
        "splits": {},
    }
    n_items = n_errors = 0
    for split in SPLITS:
        if split not in splits:
            continue
        source, out_root = splits[split]
        tasks = list_task_dirs(source)
        results = await gather_logged(f"eval:{split}", [_eval_task(ctx, split, t, out_root) for t in tasks])
        records = [
            read_json(p) for t in tasks for p in (out_root / t.name / "rollouts").glob("*/rollout.json")
        ]
        check_infra_ratio(ctx, f"eval:{split}", records)
        summary = _aggregate([t.name for t in tasks], results, ctx.config.eval.k)
        report["splits"][split] = summary
        n_items += len(tasks) * ctx.config.eval.k
        n_errors += summary["n_errors"]
    if n_items and n_errors / n_items > ctx.config.max_error_ratio:
        # Do not write report.json: an incomplete eval must not become the next baseline.
        raise StageError(f"eval: {n_errors}/{n_items} attempts failed; re-run to retry them")
    previous = _previous_report(ctx)
    if previous is not None:
        prev_split = (previous.get("splits") or {}).get("heldout", {})
        cur_split = report["splits"].get("heldout", {})
        prev, cur = prev_split.get("pass_rate"), cur_split.get("pass_rate")
        if prev is not None and cur is not None:
            report["heldout_delta"] = round(cur - prev, 4)
            report["heldout_comparable"] = prev_split.get("tasks") == cur_split.get("tasks")
    write_json(ctx.layout.eval_dir / "report.json", report)
    return {**report, "n_items": n_items, "n_errors": n_errors}
