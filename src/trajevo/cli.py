"""Paseo authoring, Harbor evaluation and training export."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys
import time

from filelock import Timeout as LockTimeout

from trajevo import __version__
from trajevo.config import ConfigError, load_config
from trajevo.deployment import setup, stop
from trajevo.export import export_run
from trajevo.fsutil import copy_tree, read_json
from trajevo.pipeline import Pipeline
from trajevo.prepare import prepare
from trajevo.state import Store


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    browser = commands.add_parser("web", help="open the local production dashboard")
    browser.add_argument("--config", default="configs/local.yaml")
    browser.add_argument("--port", type=int, default=8787)
    browser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    for name in ("setup", "feedback", "data", "resume", "evaluate", "export", "status", "stop"):
        sub = commands.add_parser(name)
        if name not in ("status", "stop"):
            sub.add_argument("--config", default="configs/local.yaml")
        if name != "setup":
            sub.add_argument("--out", required=True, type=Path)
        if name in ("feedback", "data"):
            sub.add_argument("--prompt", required=name == "feedback")
        if name in ("data", "evaluate"):
            sub.add_argument("--target", required=True, type=int, help="qualifying complete solver trajectories")
        if name == "evaluate":
            sub.add_argument("--task", required=True, type=Path)
            sub.add_argument("--user", action="store_true")
            sub.add_argument("--persona")
    return root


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
                    await stop(store)
                    store.data["status"] = "stopped"
                    store.save()
            except LockTimeout:
                return {"status": "stop_requested", "out": str(store.root)}
        summary = store.root / "export/summary.json"
        return {"id": store.data["id"], "status": store.data["status"], "out": str(store.root),
                "actors": {name: {"url": item.get("url"), "location": item.get("location", "container"), "workspace": item["workspace"],
                    "connection": str(store.root / "private" / f"{name}-connection.json")}
                    for name, item in store.data["actors"].items()},
                "summary": read_json(summary) if summary.exists() else None}
    config = load_config(args.config)
    if args.command == "setup":
        return await setup(config)
    if args.command in ("feedback", "evaluate") or (args.command == "data" and not (args.out / "run.json").exists()):
        prompt = str(args.task.resolve()) if args.command == "evaluate" else args.prompt
        if not prompt:
            raise ConfigError("new data production requires --prompt")
        target = getattr(args, "target", None)
        if target is not None and target < 1:
            raise ConfigError("--target must be positive")
        store = Store.create(args.out, config, prompt, target)
        if args.command == "evaluate":
            store.data["mode"] = "evaluate"
            store.data["evaluation_request"] = {"task": "task", "simulated_user": args.user, "persona": args.persona}
            store.save()
    else:
        store = Store(args.out)
        store.check_config(config)
        if args.command == "data":
            if store.data["status"] != "prepared":
                raise ConfigError("existing production requires the resume command")
            if args.prompt and args.prompt != store.data["prompt"]:
                raise ConfigError("prompt changed; use a new output directory")
            if args.target < 1:
                raise ConfigError("--target must be positive")
            store.data["target"] = args.target
            store.save()
    with store.lock():
        store.data.update(config=config.public(), config_sha256=config.fingerprint())
        store.save()
        (store.root / "private/stop").unlink(missing_ok=True)
        if args.command == "export":
            return export_run(store, config)
        pipeline = Pipeline(store, config)
        pipeline.harbor.retry_failed = args.command == "resume"
        if args.command == "feedback" or (args.command == "resume" and store.data["target"] is None):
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
                if store.data["status"] == "stopped":
                    await stop(store)
            return {"status": store.data["status"], "out": str(store.root), "feedback": str(store.root / "feedback.md")}
        if args.command == "evaluate" or (args.command == "resume" and store.data.get("mode") == "evaluate"):
            started = time.monotonic()
            store.data["scenes"] = [{"id": "manual", "title": "Operator-provided task", "prompt": "Evaluate the supplied task"}]
            store.data["references"] = {"status": "not_applicable", "reason": "Operator supplied a task, no external original-task corpus declared"}
            source = store.root / "work/manual/task"
            if args.command == "evaluate":
                copy_tree(args.task.resolve(), source)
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
                    await stop(store)
                store.save()
            summary = export_run(store, config)
            store.data["status"] = "completed" if summary["target_reached"] else (
                "infrastructure_error" if report.get("retryable") else "incomplete")
            store.save()
            return {"status": store.data["status"], "out": str(store.root), "report": report, **summary}
        if store.data["target"] is None:
            raise ConfigError("set a target with data --target before resuming production")
        summary = await pipeline.produce()
        return {"status": store.data["status"], "out": str(store.root), **summary}


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = asyncio.run(dispatch(args))
    except KeyboardInterrupt:
        print("Interrupted; state and completed Harbor evidence are preserved.", file=sys.stderr)
        return 130
    except (Exception, LockTimeout) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") in ("incomplete", "interrupted", "infrastructure_error", "waiting_permission", "budget_exhausted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
