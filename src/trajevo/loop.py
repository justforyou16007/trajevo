"""Iteration orchestrator: runs stages in order, skips finished ones, manages the gateway."""

from __future__ import annotations

import asyncio
import logging
import shlex
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from string import Template
from typing import Any

from trajevo.agent_cli import AgentRunner
from trajevo.config import Config
from trajevo.gateway import Gateway, RegistryResolver
from trajevo.stages import build, curate, design, eval as eval_stage, export, feedback, grade, rollout, validate
from trajevo.stages.common import Context, StageError, sweep_sandbox
from trajevo.storage import RunLayout, file_digest, read_json, write_json

log = logging.getLogger(__name__)

StageFn = Callable[[Context], Awaitable[dict[str, Any]]]

STAGES: dict[str, StageFn] = {
    "eval": eval_stage.run,
    "feedback": feedback.run,
    "design": design.run,
    "build": build.run,
    "validate": validate.run,
    "rollout": rollout.run,
    "grade": grade.run,
    "curate": curate.run,
    "export": export.run,
}
ORDER = list(STAGES)
# eval is optional for feedback (iteration 0 uses seed directions).
REQUIRES: dict[str, str | None] = {
    "eval": None,
    "feedback": None,
    "design": "feedback",
    "build": "design",
    "validate": "build",
    "rollout": "validate",
    "grade": "rollout",
    "curate": "grade",
    "export": "curate",
}
NEEDS_GATEWAY = frozenset({"eval", "validate", "rollout"})


def select_stages(only: list[str] | None) -> list[str]:
    if not only:
        return list(ORDER)
    unknown = [s for s in only if s not in STAGES]
    if unknown:
        raise ValueError(f"unknown stages {unknown}; choose from {ORDER}")
    return [s for s in ORDER if s in only]


def error_ratio(summary: dict[str, Any]) -> float:
    items = summary.get("n_items") or 0
    errors = summary.get("n_errors") or 0
    return errors / items if items else 0.0


def _quote(value: str) -> str:
    return subprocess.list2cmdline([value]) if sys.platform == "win32" else shlex.quote(value)


def _reset_eval(config: Config, layout: RunLayout) -> None:
    """A forced eval must measure the currently deployed student, so cached rollouts go."""
    shutil.rmtree(layout.eval_dir, ignore_errors=True)
    if config.eval.heldout_runs is not None:
        shutil.rmtree(config.eval.heldout_runs / f"iter_{layout.iteration:03d}", ignore_errors=True)


async def _run_train_hook(config: Config, layout: RunLayout) -> dict[str, Any] | None:
    """Runs once per distinct export: re-running export on identical data does not retrain."""
    if not config.hooks.train_cmd:
        return None
    sft = layout.export_dir / "sft.jsonl"
    marker = layout.iter_dir / ".stages" / "train_hook.json"
    digest = file_digest(sft)
    if marker.exists():
        done = read_json(marker)
        if done.get("sft_sha256") == digest and done.get("returncode") == 0:
            return {"skipped": "already trained on this export", **done}
    values = {
        "sft_path": _quote(str(layout.export_dir / "sft.jsonl")),
        "pool_path": _quote(str(config.pool_path)),
        "iter": str(layout.iteration),
        "next_iter": str(layout.iteration + 1),
    }
    cmd = Template(config.hooks.train_cmd).safe_substitute(values)  # leaves shell ${VARS} alone
    log.info("running train hook: %s", cmd)
    proc = await asyncio.create_subprocess_shell(cmd)
    result = {"returncode": await proc.wait(), "sft_sha256": digest}
    write_json(marker, result)
    return result


async def run_iteration(
    config: Config, iteration: int, only: list[str] | None = None, force: bool = False
) -> dict[str, Any]:
    """Run the pending stages of one iteration.

    ``force`` re-runs the selected stages and invalidates every later stage. Item-level results
    (built tasks, graded rollouts, …) are reused; delete them to recompute. Forcing ``eval``
    discards its rollouts so the currently deployed student is measured. A stage whose error
    ratio exceeds ``max_error_ratio`` is not marked done and stops the iteration (summary key
    ``incomplete``); re-running retries only the failed items.
    """
    layout = RunLayout(config.run_root, iteration)
    stages = select_stages(only)
    swept = sweep_sandbox(config)
    if swept:
        log.info("removed %d stale scratch dirs from %s", swept, config.sandbox_root)
    if force:
        first = ORDER.index(stages[0])
        for stage in ORDER[first:]:
            layout.clear_stage(stage)
        if "eval" in stages:
            _reset_eval(config, layout)
    pending = [s for s in stages if not layout.stage_done(s)]
    for stage in pending:
        needed = REQUIRES[stage]
        if needed is not None and needed not in pending and not layout.stage_done(needed):
            raise ValueError(f"stage {stage!r} needs {needed!r} to be done first (iteration {iteration})")
    resolver = RegistryResolver()
    ctx = Context(config=config, layout=layout, runner=AgentRunner(config), resolver=resolver)
    gateway = None
    if NEEDS_GATEWAY & set(pending):
        gateway = Gateway(config.endpoints, resolver, config.gateway.read_timeout_s)
        await gateway.start(config.gateway.host, config.gateway.port)
    summaries: dict[str, Any] = {}
    try:
        for stage in stages:
            if stage not in pending:
                summaries[stage] = {"skipped": "already done", **(layout.stage_summary(stage) or {})}
                continue
            log.info("[iter %d] stage %s", iteration, stage)
            try:
                summary = await STAGES[stage](ctx)
            except StageError as exc:
                log.error("[iter %d] %s failed: %s", iteration, stage, exc)
                summaries[stage] = {"incomplete": True, "error": str(exc)}
                summaries["incomplete"] = stage
                break
            summaries[stage] = summary
            if error_ratio(summary) > config.max_error_ratio:
                log.error("[iter %d] %s: %s/%s items failed; not marking it done",
                          iteration, stage, summary.get("n_errors"), summary.get("n_items"))
                summaries[stage] = {**summary, "incomplete": True}
                summaries["incomplete"] = stage
                break
            layout.mark_done(stage, summary)
            log.info("[iter %d] %s done: %s", iteration, stage, summary)
    finally:
        if gateway is not None:
            await gateway.stop()
    if "export" in pending and layout.stage_done("export"):
        hook = await _run_train_hook(config, layout)
        summaries["train_hook"] = hook or {
            "note": f"train on {layout.export_dir / 'sft.jsonl'} (or the pool), deploy the new "
            f"student, then run iteration {iteration + 1}"
        }
    return summaries
