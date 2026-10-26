"""Shared stage context plus the rollout, grading and teacher-sandbox primitives."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from trajevo.agent_cli import AgentRunner, Invocation, minimal_env, run_process
from trajevo.config import Config
from trajevo.gateway import RegistryResolver
from trajevo.prompt_loader import load_prompt
from trajevo.schemas import Grade, Outcome, Rubric, compute_outcome, majority_grade
from trajevo.storage import RunLayout, copy_tree, read_json, write_json
from trajevo.trajectory import build_segments, call_stats, render_transcript, rollout_issues, summarize

log = logging.getLogger(__name__)

M = TypeVar("M", bound=BaseModel)

# Rollout status. Agent statuses count towards pass rates. RETRYABLE statuses are re-run on
# later invocations (up to rollout.max_retries); after that they become ABANDONED, which is
# final and excluded from pass rates.
STATUS_OK = "ok"
STATUS_TIMEOUT = "timeout"
STATUS_CLI_FAILED = "cli_failed"
STATUS_INFRA_ERROR = "infra_error"
STATUS_SETUP_FAILED = "setup_failed"
STATUS_ABANDONED = "abandoned"
AGENT_STATUSES = frozenset({STATUS_OK, STATUS_TIMEOUT, STATUS_CLI_FAILED})
RETRYABLE = frozenset({STATUS_INFRA_ERROR, STATUS_SETUP_FAILED})

SCRATCH_TOKEN_BYTES = 16  # scratch dir names are unguessable; their parents are not listable


class StageError(RuntimeError):
    """Raised when a stage cannot produce trustworthy results (e.g. widespread infra failures)."""


@dataclass
class Context:
    config: Config
    layout: RunLayout
    runner: AgentRunner
    resolver: RegistryResolver

    def prompt(self, name: str, **variables: object) -> str:
        return load_prompt(name, self.config.prompts_dir, **variables)


def safe_id(text: str, limit: int = 48) -> str:
    """Filesystem/URL-safe id. Whenever text had to be changed, a hash keeps ids distinct."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-") or "x"
    if cleaned == text and len(cleaned) <= limit:
        return cleaned
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[: max(1, limit - 9)].rstrip('-')}-{digest}"


def check_model_file(path: Path, model: type[M]) -> str | None:
    """None if ``path`` holds valid JSON for ``model``; otherwise a description of the problem."""
    if path.is_symlink():
        return f"{path.name} must be a regular file, not a symlink"
    if not path.exists():
        return f"{path.name} was not written"
    try:
        model.model_validate(read_json(path))
    except (json.JSONDecodeError, ValidationError, UnicodeDecodeError) as exc:
        return f"{path.name} is invalid: {exc}"
    return None


def load_model(path: Path, model: type[M]) -> M:
    return model.model_validate(read_json(path))


async def gather_logged(label: str, coros: list[Any]) -> list[Any]:
    """Run item-level work concurrently; one failed item never aborts the stage."""
    results = await asyncio.gather(*coros, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            log.error("%s: item failed: %s", label, result)
    return list(results)


def n_failures(results: list[Any]) -> int:
    return sum(isinstance(r, BaseException) for r in results)


# --- scratch directories -------------------------------------------------


def _private_parent(path: Path) -> Path:
    """Create ``path`` so other scratch dirs inside it can be entered but not listed (POSIX)."""
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path, 0o711)
    return path


def scratch_dir(ctx: Context, kind: str, name: str) -> Path:
    """A fresh directory outside run_root, so agents cannot browse pipeline state from it.

    Agents of the same user could still read a sibling scratch dir by its exact name, which is
    why the name ends in a long random token and the parent cannot be listed.
    """
    parent = _private_parent(ctx.config.sandbox_root) / kind
    _private_parent(parent)
    path = parent / f"{safe_id(name, limit=100)}-{secrets.token_hex(SCRATCH_TOKEN_BYTES)}"
    path.mkdir()
    return path


def sweep_sandbox(config: Config) -> int:
    """Remove scratch dirs left behind by crashed runs (older than ``sandbox_max_age_h``)."""
    root = config.sandbox_root
    if not root.exists():
        return 0
    cutoff = time.time() - config.sandbox_max_age_h * 3600
    removed = 0
    for kind_dir in (p for p in root.iterdir() if p.is_dir()):
        for entry in (p for p in kind_dir.iterdir() if p.is_dir()):
            if entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
    return removed


def find_symlinks(path: Path) -> list[str]:
    if path.is_symlink():
        return [path.name]
    if not path.is_dir():
        return []
    return sorted(p.relative_to(path).as_posix() for p in path.rglob("*") if p.is_symlink())


def _copy_in(src: Path, dst: Path) -> None:
    if src.is_dir() and not src.is_symlink():
        copy_tree(src, dst)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst, follow_symlinks=False)


async def run_teacher_isolated(
    ctx: Context,
    role: str,
    prompt: str,
    inputs: dict[str, Path],
    outputs: list[str],
    dest: Path,
    check: Callable[[Path], str | None],
    optional_outputs: tuple[str, ...] = (),
) -> None:
    """Run a teacher in a scratch dir holding only ``inputs``; copy declared outputs to ``dest``.

    The agent never sees the task's state files (status.json, rollouts/, …) and cannot alter
    its inputs: they are copied in, never back. Outputs containing symlinks are rejected, so a
    teacher cannot smuggle in files from elsewhere on disk.
    """
    work = scratch_dir(ctx, role, dest.name)

    def full_check(scratch: Path) -> str | None:
        links = [link for name in [*outputs, *optional_outputs] for link in find_symlinks(scratch / name)]
        if links:
            return f"outputs must not contain symlinks: {links[:5]}"
        return check(scratch)

    try:
        for name, src in inputs.items():
            await asyncio.to_thread(_copy_in, src, work / name)
        await ctx.runner.run_teacher(
            role, work, prompt, lambda: full_check(work), log_path=dest / ".trajevo" / f"{role}.log"
        )
        for name in [*outputs, *optional_outputs]:
            if (work / name).exists():
                await asyncio.to_thread(_copy_in, work / name, dest / name)
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)


# --- rollouts ------------------------------------------------------------


def _classify(result: Any, stats: dict[str, Any], issues: list[str], drained: bool) -> str:
    """Tell infrastructure failures (retry) from agent failures (count against the model).

    4xx answers such as "prompt longer than max-model-len" are the agent's problem; 5xx,
    connection and stream errors are the serving side's.
    """
    if stats["n_ok"] == 0 or not drained or stats["last_infra_failed"]:
        return STATUS_INFRA_ERROR
    if result.timed_out:
        return STATUS_TIMEOUT
    if result.returncode != 0:
        return STATUS_CLI_FAILED
    if "no main segment" in issues:
        return STATUS_INFRA_ERROR
    return STATUS_OK


def needs_rerun(record: dict[str, Any] | None) -> bool:
    return record is None or record.get("status") in RETRYABLE


def _finalize_status(record: dict[str, Any], status: str, max_retries: int) -> dict[str, Any]:
    if status in RETRYABLE and record["n_runs"] > max_retries:
        return {**record, "status": STATUS_ABANDONED, "abandoned_reason": status}
    return {**record, "status": status}


def _setup_env(ctx: Context, harness: str, home: Path) -> dict[str, str]:
    names = [*ctx.config.harnesses[harness].env_passthrough, *ctx.config.rollout.setup_env_passthrough]
    return {**minimal_env(names), "HOME": str(home)}


async def _run_setup(ctx: Context, harness: str, task_dir: Path, workspace: Path, rollout_dir: Path, home: Path) -> bool:
    script = task_dir / "setup.sh"
    if not script.exists():
        return True
    invocation = Invocation(argv=("bash", str(script.resolve())), env={}, stdin_text=None)
    result = await run_process(
        invocation,
        workspace,
        ctx.config.rollout.setup_timeout_s,
        rollout_dir / "setup.log",
        base_env=_setup_env(ctx, harness, home),
    )
    return result.returncode == 0 and not result.timed_out


async def do_rollout(
    ctx: Context, task_dir: Path, harness: str, rollout_id: str, rollout_dir: Path
) -> dict[str, Any]:
    """Run one attempt of ``harness`` on the task and extract its trajectory.

    The agent works in a scratch copy of the workspace outside run_root, with its own HOME;
    the final state is copied back to ``rollout_dir/workspace``. Results are cached unless they
    are retryable (infra / setup failures, up to ``rollout.max_retries`` re-runs).
    """
    record_path = rollout_dir / "rollout.json"
    previous = read_json(record_path) if record_path.exists() else None
    if not needs_rerun(previous):
        return previous  # type: ignore[return-value]
    for name in ("outcome.json", "grade.json"):
        (rollout_dir / name).unlink(missing_ok=True)
    rollout_dir.mkdir(parents=True, exist_ok=True)
    max_retries = ctx.config.rollout.max_retries
    work = scratch_dir(ctx, "rollout", rollout_id)
    workspace, home = work / "workspace", work / "home"
    home.mkdir()
    key = f"{rollout_id}-{secrets.token_hex(8)}"  # unique per attempt: stale CLIs cannot write into a new log
    endpoint = ctx.config.harnesses[harness].endpoint
    gateway_log = rollout_dir / "gateway.jsonl"
    record: dict[str, Any] = {
        "rollout_id": rollout_id,
        "rollout_key": key,
        "harness": harness,
        "n_runs": (previous or {}).get("n_runs", 0) + 1,
    }
    try:
        await asyncio.to_thread(copy_tree, task_dir / "workspace", workspace)
        async with ctx.runner.harness_slot(harness):
            if not await _run_setup(ctx, harness, task_dir, workspace, rollout_dir, home):
                record = _finalize_status(record, STATUS_SETUP_FAILED, max_retries)
                write_json(record_path, record)
                return record
            gateway_log.unlink(missing_ok=True)
            ctx.resolver.register(key, gateway_log, endpoint=endpoint)
            try:
                instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
                result = await ctx.runner.run_rollout(
                    harness, workspace, instruction, key, rollout_dir / "cli_stdout.log", home=home
                )
                drained = await ctx.resolver.drain(key)
                if not drained:
                    log.warning("%s: requests still in flight after the CLI exited; log is incomplete", key)
            finally:
                ctx.resolver.unregister(key)
        await asyncio.to_thread(copy_tree, workspace, rollout_dir / "workspace")
    finally:
        await asyncio.to_thread(shutil.rmtree, work, True)
    segments = await asyncio.to_thread(build_segments, gateway_log, ctx.config.trajectory.compaction_markers)
    stats = await asyncio.to_thread(call_stats, gateway_log)
    issues = rollout_issues(segments)
    write_json(rollout_dir / "trajectory.json", {"segments": [asdict(s) for s in segments]})
    (rollout_dir / "transcript.md").write_text(render_transcript(segments), encoding="utf-8")
    status = _classify(result, stats, issues, drained)
    record = _finalize_status(
        {
            **record,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "duration_s": result.duration_s,
            "calls": stats,
            "stats": summarize(segments),
            "issues": issues,
            "exportable": status == STATUS_OK and not issues,
        },
        status,
        max_retries,
    )
    if stats["other_protocols"]:
        log.error("%s: calls in unsupported protocols %s were not captured", key, stats["other_protocols"])
    write_json(record_path, record)
    return record


# --- grading -------------------------------------------------------------


def _grade_check(path: Path, item_ids: list[str]) -> str | None:
    problem = check_model_file(path, Grade)
    if problem:
        return problem
    graded = {v.id for v in load_model(path, Grade).verdicts}
    missing = [i for i in item_ids if i not in graded]
    return f"grade.json is missing verdicts for {missing}" if missing else None


async def _judge_once(ctx: Context, task_dir: Path, rollout_dir: Path, vote: int, item_ids: list[str]) -> Grade:
    dest = rollout_dir / f"judge_{vote}"
    prompt = ctx.prompt("judge", item_ids=", ".join(item_ids))
    await run_teacher_isolated(
        ctx,
        "judge",
        prompt,
        inputs={
            "workspace": rollout_dir / "workspace",
            "rubric.json": task_dir / "rubric.json",
            "instruction.md": task_dir / "instruction.md",
            "transcript.md": rollout_dir / "transcript.md",
        },
        outputs=["grade.json"],
        dest=dest,
        check=lambda work: _grade_check(work / "grade.json", item_ids),
    )
    return load_model(dest / "grade.json", Grade)


async def do_grade(ctx: Context, task_dir: Path, rollout_dir: Path) -> Outcome | None:
    """Judge one rollout (majority over ``judge_votes``) and store grade.json + outcome.json.

    Returns None (and stores nothing) for rollouts that are not agent attempts.
    """
    outcome_path = rollout_dir / "outcome.json"
    if outcome_path.exists():
        return Outcome.model_validate(read_json(outcome_path))
    record = read_json(rollout_dir / "rollout.json")
    status = record.get("status")
    if status not in AGENT_STATUSES:
        return None
    rubric = load_model(task_dir / "rubric.json", Rubric)
    if status != STATUS_OK:
        # Timed out or crashed: a failed attempt. Not judged, never exported.
        outcome = Outcome(score=0.0, passed=False, missing_items=tuple(i.id for i in rubric.items))
    else:
        item_ids = [i.id for i in rubric.items]
        votes = [
            await _judge_once(ctx, task_dir, rollout_dir, v, item_ids)
            for v in range(ctx.config.grading.judge_votes)
        ]
        grade = majority_grade(votes)
        write_json(rollout_dir / "grade.json", grade.model_dump())
        outcome = compute_outcome(rubric, grade, ctx.config.grading.pass_threshold)
    write_json(outcome_path, outcome.model_dump())
    return outcome


async def rollout_and_grade(
    ctx: Context, task_dir: Path, harness: str, rollout_id: str, rollout_dir: Path
) -> tuple[dict[str, Any], Outcome | None]:
    """Judge failures raise (AgentError), so callers never mistake them for a failed attempt."""
    record = await do_rollout(ctx, task_dir, harness, rollout_id, rollout_dir)
    return record, await do_grade(ctx, task_dir, rollout_dir)


def make_rollout_id(ctx: Context, task_id: str, source: str, k: int) -> str:
    return safe_id(f"i{ctx.layout.iteration}-{task_id}-{source}-{k}", limit=120)


def check_infra_ratio(ctx: Context, label: str, records: list[dict[str, Any]]) -> None:
    """Abort when most rollouts never reached the model: results would only measure the outage."""
    if not records:
        return
    retryable = sum(r.get("status") in RETRYABLE for r in records)
    if retryable / len(records) > ctx.config.max_error_ratio:
        raise StageError(
            f"{label}: {retryable}/{len(records)} rollouts failed for infrastructure or setup reasons "
            "(endpoint down, unsupported protocol, gateway errors, setup.sh). Fix and re-run; they are "
            f"retried up to {ctx.config.rollout.max_retries} more times."
        )
