"""Paseo authoring, Harbor evaluation and training export.

Run `trajevo` and talk to the desk agent in Paseo; it drives runs through the `trajevo mcp` tools.
`start` is the engine those tools launch: it creates a run, continues one, or reuses another
run's analysis. `stop` ends a run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
import time

from filelock import Timeout as LockTimeout

from trajevo import __version__
from trajevo import runs
from trajevo.config import Config, ConfigError, load_config
from trajevo.deployment import setup, stop
from trajevo.export import export_run
from trajevo.pipeline import Pipeline
from trajevo.prepare import prepare
from trajevo.state import Store

STARTED = time.time()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command")
    desk = commands.add_parser("desk", help="talk to the desk agent in Paseo (the default command)")
    desk.add_argument("--config", default="configs/local.yaml")
    desk.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    tools = commands.add_parser("mcp", help="serve the desk's MCP tools over stdio")
    tools.add_argument("--project", required=True, type=Path)
    tools.add_argument("--config", required=True, type=Path)
    browser = commands.add_parser("web", help="open the read-only progress dashboard")
    browser.add_argument("--port", type=int, default=8787)
    browser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    commands.add_parser("setup", help="check host tools and build images").add_argument("--config", default="configs/local.yaml")
    start = commands.add_parser("start", help="create, continue or fork a production run")
    start.add_argument("--config", default="configs/local.yaml")
    start.add_argument("--out", required=True, type=Path)
    start.add_argument("--prompt", help="request for a new run: business goals, paths or links")
    start.add_argument("--target", type=int, help="qualifying complete solver trajectories; omit to stop after analysis")
    start.add_argument("--fork-from", type=Path, help="reuse the finished analysis of another run in a new --out")
    start.add_argument("--rewind-scene", help="replace this scene's author session before continuing")
    start.add_argument("--reset-workspace", action="store_true", help="with --rewind-scene: archive the scene workspace too")
    commands.add_parser("stop", help="stop a run").add_argument("--out", required=True, type=Path)
    return root


def fork_run(source: Path, out: Path, config: Config, target: int | None) -> Store:
    return runs.fork(Store(source), out, config, target)


def open_run(args: argparse.Namespace, config: Config) -> tuple[Store, bool]:
    """The run to work on and whether it already existed (and so is being continued)."""
    if args.target is not None and args.target < 1:
        raise ConfigError("--target must be positive")
    if args.reset_workspace and not args.rewind_scene:
        raise ConfigError("--reset-workspace needs --rewind-scene")
    if args.fork_from:
        if args.prompt or args.rewind_scene:
            raise ConfigError("a forked run reuses the source prompt and starts its authors fresh")
        return fork_run(args.fork_from, args.out, config, args.target), False
    if not (args.out / "run.json").exists():
        if not args.prompt:
            raise ConfigError("a new run needs --prompt")
        if args.rewind_scene:
            raise ConfigError("--rewind-scene applies to an existing run")
        return Store.create(args.out, config, args.prompt, args.target), False
    store = Store(args.out)
    store.check_config(config)
    if args.prompt and args.prompt != store.data["prompt"]:
        raise ConfigError("prompt changed; use a new output directory")
    return store, True


def apply_target(store: Store, target: int | None) -> None:
    """Give an analysed run its target; call only while holding the run lock."""
    if target is None or target == store.data["target"]:
        return
    if store.data["target"] is not None:
        raise ConfigError("this run already has a target; use a new output directory for another")
    store.data["target"] = target
    store.save()


async def release(store: Store) -> None:
    """A finished run keeps no containers; continuing recreates them over the same files.
    An author waiting for an answer in its session page keeps its container."""
    if store.data["status"] == "waiting_permission":
        return
    try:
        running = await stop(store)
    except Exception as exc:  # the run's own result or error must survive a failed cleanup
        print(f"Could not remove this run's containers ({exc}); `trajevo stop` tries again.", file=sys.stderr)
        return
    if running:
        print(f"{running} Harbor evaluation(s) keep running in the background and keep the model gateway; "
              "`trajevo start` collects their results without buying them again, `trajevo stop` ends them.", file=sys.stderr)


def clear_stale_stop(store: Store) -> None:
    """Starting again cancels an earlier stop, but not one requested after this process was launched:
    `runs.launch` passes its launch time, and a stop between launch and this point must still hold."""
    marker = store.root / "private/stop"
    launched = float(os.environ.get("TRAJEVO_LAUNCHED_AT") or STARTED)
    if marker.exists() and marker.stat().st_mtime < launched:
        marker.unlink(missing_ok=True)


async def analyse(store: Store, config: Config, pipeline: Pipeline) -> dict:
    started = time.monotonic()
    try:
        await pipeline.deployment.gateway()
        await prepare(store, config, pipeline.deployment)
    except BaseException:
        store.data["status"] = "interrupted"
        raise
    finally:
        store.data["elapsed_s"] += time.monotonic() - started
        store.save()
    return {"status": store.data["status"], "out": str(store.root), "feedback": str(store.root / "feedback.md")}


async def run_evaluation(store: Store, config: Config, pipeline: Pipeline) -> dict:
    started = time.monotonic()
    store.data["scenes"] = [{"id": "manual", "title": "Operator-provided task", "prompt": "Evaluate the supplied task"}]
    store.data["references"] = {"status": "not_applicable", "reason": "Operator supplied a task, no external original-task corpus declared"}
    store.save()
    try:
        await pipeline.start()
        store.data["status"] = "evaluating"
        store.save()
        report = await pipeline.submit("manual", store.data["evaluation_request"])
    except BaseException:
        store.data["status"] = "interrupted"
        raise
    finally:
        store.data["elapsed_s"] += time.monotonic() - started
        if (store.root / "private/stop").exists():
            store.data["status"] = "stopped"
        store.save()
    summary = export_run(store, config)
    if store.data["status"] != "stopped":
        store.data["status"] = "completed" if summary["target_reached"] else (
            "infrastructure_error" if report.get("retryable") else "incomplete")
    store.save()
    return {"status": store.data["status"], "out": str(store.root), "report": report, **summary}


async def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "web":
        from trajevo.web import serve
        await serve(Path.cwd(), args.port, not args.no_open)
        return {}
    if args.command == "stop":
        return await runs.stop(args.out)
    if args.command in (None, "desk"):
        from trajevo.desk import run_desk
        await run_desk(Path.cwd(), Path(getattr(args, "config", "configs/local.yaml")), not getattr(args, "no_open", False))
        return {}
    config = load_config(args.config)
    if args.command == "setup":
        return await setup(config)
    store, continuing = open_run(args, config)
    with store.lock():
        if continuing:  # another worker may have saved since it was opened; never write a stale copy
            store = Store(store.root)
            apply_target(store, args.target)
        store.data.update(config=config.public(), config_sha256=config.fingerprint())
        store.save()
        clear_stale_stop(store)
        pipeline = Pipeline(store, config)
        # Continuing a run is the operator's explicit authorization to retry definite infrastructure errors.
        pipeline.harbor.retry_failed = continuing
        try:
            if store.data.get("mode") == "evaluate":
                return await run_evaluation(store, config, pipeline)
            if getattr(args, "rewind_scene", None):
                await pipeline.rewind(args.rewind_scene, args.reset_workspace)
            if store.data["target"] is None:
                return await analyse(store, config, pipeline)
            summary = await pipeline.produce()
            return {"status": store.data["status"], "out": str(store.root), **summary}
        finally:
            await release(store)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "mcp":
        from trajevo.mcp import serve
        return serve(args.project, args.config)
    try:
        result = asyncio.run(dispatch(args))
    except KeyboardInterrupt:
        if args.command in (None, "desk"):
            print("Desk closed; runs keep going. Run `trajevo` again to return to the same conversation.", file=sys.stderr)
            return 0
        print("Interrupted; state and Harbor evidence are preserved. Evaluations already running finish in the "
              "background: `trajevo start` collects them, `trajevo stop` ends them.", file=sys.stderr)
        return 130
    except (Exception, LockTimeout) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if result:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") in ("incomplete", "interrupted", "infrastructure_error", "waiting_permission", "budget_exhausted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
