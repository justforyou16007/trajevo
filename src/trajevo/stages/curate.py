"""Curate: per-task pass rate -> which rollouts become training data; difficulty report."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.schemas import Outcome
from trajevo.stages.common import AGENT_STATUSES, STATUS_OK, Context
from trajevo.stages.rollout import STUDENT
from trajevo.stages.validate import STRONG, is_usable
from trajevo.storage import list_task_dirs, read_json, write_json

ROUTE_STRONG = "strong_fallback"  # student never passed
ROUTE_STUDENT = "student"  # 0 < p < 1
ROUTE_TOO_EASY = "too_easy"  # p == 1
ROUTE_KEEP_EASY = "student_easy"  # p == 1 but drop_too_easy is off


@dataclass(frozen=True)
class Attempt:
    rollout_dir: Path
    source: str
    outcome: Outcome
    stats: dict[str, Any]
    status: str
    exportable: bool  # complete trajectory without truncation / errors (see rollout.json issues)


def n_ungraded(task_dir: Path, source: str) -> int:
    """Agent attempts without an outcome (judge failed): they are missing from the pass rate."""
    count = 0
    for rollout_dir in (task_dir / "rollouts").glob(f"{source}-*"):
        record_path = rollout_dir / "rollout.json"
        if record_path.exists() and not (rollout_dir / "outcome.json").exists():
            count += read_json(record_path).get("status") in AGENT_STATUSES
    return count


def _attempts(task_dir: Path, source: str) -> list[Attempt]:
    attempts = []
    for rollout_dir in sorted((task_dir / "rollouts").glob(f"{source}-*")):
        outcome_path = rollout_dir / "outcome.json"
        record_path = rollout_dir / "rollout.json"
        if not outcome_path.exists() or not record_path.exists():
            continue
        record = read_json(record_path)
        status = record.get("status", "")
        if status not in AGENT_STATUSES:
            continue  # environment problems do not count towards the pass rate
        outcome = Outcome.model_validate(read_json(outcome_path))
        exportable = status == STATUS_OK and bool(record.get("exportable", False))
        attempts.append(Attempt(rollout_dir, source, outcome, record.get("stats", {}), status, exportable))
    return attempts


def _best(attempts: list[Attempt], cap: int) -> list[Attempt]:
    """Passed and complete attempts only: a passing but truncated trajectory is never training data."""
    passed = [a for a in attempts if a.outcome.passed and a.exportable]
    return sorted(passed, key=lambda a: (-a.outcome.score, a.rollout_dir.name))[:cap]


def route_task(task_dir: Path, cap: int, drop_too_easy: bool) -> tuple[str | None, float | None, list[Attempt], list[Attempt]]:
    """Return (route, pass rate, selected attempts, failed student attempts)."""
    student = _attempts(task_dir, STUDENT)
    if not student:
        return None, None, [], []
    rate = sum(a.outcome.passed for a in student) / len(student)
    failed = [a for a in student if not a.outcome.passed and a.status == STATUS_OK]  # pair candidates
    if rate == 0:
        return ROUTE_STRONG, rate, _best(_attempts(task_dir, STRONG), cap), failed
    if rate == 1:
        if drop_too_easy:
            return ROUTE_TOO_EASY, rate, [], failed
        return ROUTE_KEEP_EASY, rate, _best(student, cap), failed
    return ROUTE_STUDENT, rate, _best(student, cap), failed


def _bucket(rate: float) -> str:
    if rate == 0:
        return "0"
    if rate == 1:
        return "1"
    if rate <= 0.3:
        return "(0,0.3]"
    if rate <= 0.7:
        return "(0.3,0.7]"
    return "(0.7,1)"


def _category(task_dir: Path) -> str:
    path = task_dir / "direction.json"
    return read_json(path).get("category", "?") if path.exists() else "?"


async def run(ctx: Context) -> dict[str, Any]:
    cfg = ctx.config.curation
    selection, tasks = [], []
    buckets: dict[str, int] = {}
    by_category: dict[str, list[float]] = {}
    for task_dir in list_task_dirs(ctx.layout.tasks_dir):
        if not is_usable(task_dir):
            continue
        route, rate, chosen, failed = route_task(task_dir, cfg.cap_per_task, cfg.drop_too_easy)
        if route is None or rate is None:
            continue
        category = _category(task_dir)
        compactions = [a.stats.get("n_compactions", 0) for a in _attempts(task_dir, STUDENT)]
        tasks.append(
            {
                "task_id": task_dir.name,
                "category": category,
                "pass_rate": round(rate, 4),
                "route": route,
                "n_selected": len(chosen),
                "n_ungraded": n_ungraded(task_dir, STUDENT),
                "mean_compactions": round(sum(compactions) / len(compactions), 3) if compactions else 0,
            }
        )
        buckets[_bucket(rate)] = buckets.get(_bucket(rate), 0) + 1
        by_category.setdefault(category, []).append(rate)
        for attempt, rejected in [(a, False) for a in chosen] + [(a, True) for a in failed]:
            selection.append(
                {
                    "task_id": task_dir.name,
                    "rollout": attempt.rollout_dir.relative_to(ctx.layout.iter_dir).as_posix(),
                    "source": attempt.source,
                    "score": attempt.outcome.score,
                    "category": category,
                    "rejected": rejected,
                }
            )
    difficulty = {
        "tasks": tasks,
        "buckets": buckets,
        "by_category": {c: round(sum(r) / len(r), 4) for c, r in by_category.items()},
    }
    write_json(ctx.layout.curate_dir / "difficulty.json", difficulty)
    write_json(ctx.layout.curate_dir / "selection.json", selection)
    return {
        "n_tasks": len(tasks),
        "n_ungraded": sum(t["n_ungraded"] for t in tasks),
        "n_selected": sum(not s["rejected"] for s in selection),
        "buckets": buckets,
    }
