"""Paseo authoring, Harbor evaluation and training export.

`start` is the only lifecycle command besides `stop`: it creates a run, continues an existing
one, or reuses another run's analysis. Authors are driven by host messages after that.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from filelock import Timeout as LockTimeout

from trajevo import __version__
from trajevo.config import Config, ConfigError, load_config
from trajevo.deployment import setup, stop
from trajevo.export import export_run
from trajevo.fsutil import copy_tree, read_json
from trajevo.pipeline import Pipeline
from trajevo.prepare import fork_analysis, prepare
from trajevo.state import Store


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    browser = commands.add_parser("web", help="open the local production dashboard")
    browser.add_argument("--config", default="configs/local.yaml")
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
    evaluate = commands.add_parser("evaluate", help="evaluate one existing task")
    evaluate.add_argument("--config", default="configs/local.yaml")
    evaluate.add_argument("--out", required=True, type=Path)
    evaluate.add_argument("--task", required=True, type=Path)
    evaluate.add_argument("--target", required=True, type=int, help="qualifying complete solver trajectories")
    evaluate.add_argument("--user", action="store_true")
    evaluate.add_argument("--persona")
    for name in ("export", "status", "stop"):
        sub = commands.add_parser(name)
        if name == "export":
            sub.add_argument("--config", default="configs/local.yaml")
        sub.add_argument("--out", required=True, type=Path)
    return root


def fork_run(source: Path, out: Path, config: Config, target: int | None) -> Store:
    origin = Store(source)
    store = Store.create(out, config, origin.data["prompt"], target)
    fork_analysis(origin, store)
    return store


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
    store.data["status"] = "completed" if summary["target_reached"] else (
        "infrastructure_error" if report.get("retryable") else "incomplete")
    store.save()
    return {"status": store.data["status"], "out": str(store.root), "report": report, **summary}


async def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "web":
        from trajevo.web import serve
        await serve(Path.cwd(), args.config, args.port, not args.no_open)
        return {}
    if args.command in ("status", "stop"):
        store = Store(args.out)
        if args.command == "stop":
            marker = store.root / "private/stop"
            marker.parent.mkdir(exist_ok=True)
            marker.touch()
            try:
                with store.lock():
                    # No TrajEvo process runs this output, so this is the hard stop: evaluations it left
                    # in the background end now, unscored, and continuing the run retries them.
                    for submission in store.data["submissions"].values():
                        if submission.get("status") == "evaluating":
                            submission.update(status="infrastructure_error",
                                              error="stopped by the operator during evaluation; continuing the run retries it")
                    store.data["status"] = "stopped"
                    store.save()
                    await stop(store, terminate_evaluations=True)
            except LockTimeout:
                return {"status": "stop_requested", "out": str(store.root)}
        summary = store.root / "export/summary.json"
        return {"id": store.data["id"], "status": store.data["status"], "out": str(store.root),
                "actors": {name: {"url": item.get("url"), "location": item.get("location", "container"), "workspace": item.get("workspace"),
                    "epoch": item.get("epoch"), "declared": item.get("declared"),
                    "connection": str(store.root / "private" / f"{name}-connection.json")}
                    for name, item in store.data["actors"].items()},
                "summary": read_json(summary) if summary.exists() else None}
    config = load_config(args.config)
    if args.command == "setup":
        return await setup(config)
    if args.command == "export":
        store = Store(args.out)
        store.check_config(config)
        with store.lock():
            return export_run(store, config)
    if args.command == "evaluate":
        if args.target < 1:
            raise ConfigError("--target must be positive")
        store, continuing = Store.create(args.out, config, str(args.task.resolve()), args.target), False
        store.data["mode"] = "evaluate"
        store.data["evaluation_request"] = {"task": "task", "simulated_user": args.user, "persona": args.persona}
        copy_tree(args.task.resolve(), store.root / "work/manual/task")
        store.save()
    else:
        store, continuing = open_run(args, config)
    with store.lock():
        if continuing:  # another worker may have saved since it was opened; never write a stale copy
            store = Store(store.root)
            apply_target(store, args.target)
        store.data.update(config=config.public(), config_sha256=config.fingerprint())
        store.save()
        (store.root / "private/stop").unlink(missing_ok=True)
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
    try:
        result = asyncio.run(dispatch(args))
    except KeyboardInterrupt:
        print("Interrupted; state and Harbor evidence are preserved. Evaluations already running finish in the "
              "background: `trajevo start` collects them, `trajevo stop` ends them.", file=sys.stderr)
        return 130
    except (Exception, LockTimeout) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") in ("incomplete", "interrupted", "infrastructure_error", "waiting_permission", "budget_exhausted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
