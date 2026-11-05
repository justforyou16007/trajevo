"""Paseo authoring, Harbor evaluation and training export.

After `trajevo setup`, talk to the desk in Paseo (project `trajevo-desk`); it drives runs through
the `trajevo mcp` tools, and `trajevo` opens it. `start` is the engine those tools launch: it
creates a run, continues one, or reuses another run's analysis. `stop` ends a run.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import time

from filelock import Timeout as LockTimeout

from trajevo import __version__
from trajevo.interfaces import runs
from trajevo.core.config import Config, ConfigError, load_config
from trajevo.agents.deployment import setup, stop
from trajevo.data.export import export_run
from trajevo.production.pipeline import Pipeline
from trajevo.production.prepare import prepare
from trajevo.core.state import Store
from trajevo.interfaces.notify import Notifier

STARTED = time.time()


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--config", default="configs/local.yaml")
    root.add_argument("--no-open", action="store_true", help="print the desk's Paseo page without opening it")
    commands = root.add_subparsers(dest="command")
    tools = commands.add_parser("mcp", help="serve the desk's MCP tools over stdio")
    tools.add_argument("--project", required=True, type=Path)
    tools.add_argument("--config", required=True, type=Path)
    browser = commands.add_parser("web", help="open the read-only progress dashboard")
    browser.add_argument("--port", type=int, default=8787)
    browser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    commands.add_parser("setup", help="build images and set up the desk in Paseo").add_argument("--config", default="configs/local.yaml")
    start = commands.add_parser("start", help="create, continue or fork a production run")
    start.add_argument("--config", default="configs/local.yaml")
    start.add_argument("--out", required=True, type=Path)
    start.add_argument("--prompt", help="request for a new run: business goals, paths or links")
    start.add_argument("--target", type=int, help="qualifying complete solver trajectories; omit to stop after analysis")
    start.add_argument("--fork-from", type=Path, help="reuse the finished analysis of another run in a new --out")
    start.add_argument("--rewind-scene", help="replace this scene's author session before continuing")
    start.add_argument("--reset-workspace", action="store_true", help="with --rewind-scene: archive the scene workspace too")
    commands.add_parser("stop", help="stop a run").add_argument("--out", required=True, type=Path)
    wiki = commands.add_parser("wiki", help="record analysis findings in the project's knowledge base (host analysis)")
    wiki.add_argument("--project", required=True, type=Path)
    wiki.add_argument("--config", required=True, type=Path)
    wiki.add_argument("--run", required=True, help="the run whose analysis records this")
    actions = wiki.add_subparsers(dest="action", required=True)
    from trajevo.production.wiki import EDGES, FIELDS
    for kind, fields in FIELDS.items():
        if kind == "idea":
            continue  # task directions are the scenes the desk plans, recorded by the host
        record = actions.add_parser(kind, help=f"record or update a {kind}")
        record.add_argument("slug")
        record.add_argument("--update", action="store_true", help="change an existing entry; evidence is appended")
        for name in fields:
            record.add_argument(f"--{name}")
    link = actions.add_parser("link", help="link two entries")
    link.add_argument("source", help="kind:slug, for example idea:inbox-triage")
    link.add_argument("type", choices=sorted(EDGES))
    link.add_argument("target")
    link.add_argument("--evidence", default="")
    show = actions.add_parser("show", help="print the query pack, or one entry's page")
    show.add_argument("node", nargs="?")
    return root


def wiki_command(args: argparse.Namespace) -> int:
    from trajevo.production.wiki import FIELDS, RUN, Wiki, WikiError
    try:
        wiki = Wiki(args.project, load_config(args.config))
        if not RUN.fullmatch(args.run):
            raise WikiError("--run must be a run name")
        if args.action == "show":
            nodes, edges = wiki.model(pending_run=args.run)
            if args.node and args.node not in nodes:
                raise WikiError(f"unknown node {args.node}")
            if not args.node:
                wiki.regenerate()  # the shared pages stay published knowledge only
            print(wiki.page(args.node, nodes, edges) if args.node else wiki.pack(pending_run=args.run))
            return 0
        if args.action == "link":
            wiki.link(args.source, args.target, args.type, run=args.run, evidence=args.evidence)
        else:
            fields = {name: getattr(args, name) for name in FIELDS[args.action] if getattr(args, name) is not None}
            wiki.record(args.action, args.slug, fields, run=args.run, update=args.update)
        print(wiki.pack(pending_run=args.run))  # what this analysis now sees, its own drafts included
        return 0
    except (WikiError, ConfigError) as exc:
        print(f"trajevo wiki: {exc}", file=sys.stderr)
        return 2


def open_run(args: argparse.Namespace, config: Config) -> tuple[Store, bool]:
    """The run to work on and whether it already existed (and so is being continued)."""
    if args.target is not None and args.target < 1:
        raise ConfigError("--target must be positive")
    if args.reset_workspace and not args.rewind_scene:
        raise ConfigError("--reset-workspace needs --rewind-scene")
    if args.fork_from:
        if args.prompt or args.rewind_scene:
            raise ConfigError("a forked run reuses the source prompt and starts its authors fresh")
        return runs.fork(Store(args.fork_from), args.out, config, args.target), False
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
    """A finished run keeps its author containers stopped and removes the rest; continuing starts
    them again over the same files. An author waiting for an answer in its session page keeps running."""
    if store.data["status"] == "waiting_permission":
        return
    try:
        running = await stop(store)
    except Exception as exc:  # the run's own result or error must survive a failed cleanup
        print(f"Could not release this run's containers ({exc}); `trajevo stop` tries again.", file=sys.stderr)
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


async def work(args: argparse.Namespace, config: Config, store: Store, continuing: bool, notifier: Notifier | None) -> dict:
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
        watching = None
        if notifier:
            notifier.store = store  # the live state the pipeline changes
            watching = asyncio.create_task(notifier.watch())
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
            if watching:
                watching.cancel()
                with suppress(asyncio.CancelledError, Exception):  # a failed watcher must not stop the cleanup
                    await watching
            await release(store)
            if notifier:
                notifier.scan()  # the last change is recorded while this process still holds the run


async def settle(store: Store, notifier: Notifier | None) -> None:
    """The run is free for its next step; this process then announces the last events to the desk."""
    runs.finish_launch(store)
    if notifier:
        await notifier.finish()


async def open_desk(args: argparse.Namespace) -> dict:
    import webbrowser
    from trajevo.interfaces.desk import link
    page = link(load_config(args.config))
    if not page:
        raise ConfigError("the desk is not set up yet: run `trajevo setup` first")
    print(f"TrajEvo desk: {page}\nIn Paseo, open the project trajevo-desk and talk to the TrajEvo provider there; "
          "each new workspace of that project is a new, separate conversation.", flush=True)
    if not args.no_open:
        await asyncio.to_thread(webbrowser.open, page)
    return {}


async def dispatch(args: argparse.Namespace) -> dict:
    if args.command == "web":
        from trajevo.interfaces.web import serve
        await serve(Path.cwd(), args.port, not args.no_open)
        return {}
    if args.command == "stop":
        return await runs.stop(args.out)
    if args.command is None:
        return await open_desk(args)
    config = load_config(args.config)
    os.environ["TRAJEVO_CONFIG"] = str(Path(args.config).resolve())  # the analysis records findings with it
    if args.command == "setup":
        from trajevo.interfaces.desk import setup_desk
        images = await setup(config)
        return {**images, "desk": await setup_desk(Path.cwd(), Path(args.config), config)}
    store, continuing = open_run(args, config)
    # A run started from a desk conversation reports what happens to it there.
    notifier = Notifier(store, config) if (store.data.get("desk") or {}).get("agent") else None
    try:
        result = await work(args, config, store, continuing, notifier)
    except (KeyboardInterrupt, asyncio.CancelledError, LockTimeout):
        raise  # interrupted, or another process holds the run: nothing to report from here
    except BaseException:
        await settle(store, notifier)
        raise
    await settle(store, notifier)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "mcp":
        from trajevo.interfaces.mcp import serve
        return serve(args.project, args.config)
    if args.command == "wiki":
        return wiki_command(args)
    try:
        result = asyncio.run(dispatch(args))
    except KeyboardInterrupt:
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
