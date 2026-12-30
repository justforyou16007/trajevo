"""TrajEvo: the desk plans directions, producer sessions write tasks, `trajevo submit` evaluates
them, and accepted trajectories are exported for training.

After `trajevo setup`, talk to the desk in Paseo (project `trajevo-desk`); it works through these
commands. Producer sessions, one per assignment, use `submit`, `check`, `status`, `claim`, `note`,
`done` and `blocked`.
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

from filelock import FileLock
from filelock import Timeout as LockTimeout

from trajevo import __version__
from trajevo.core.config import Config, ConfigError, load_config
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store
from trajevo.interfaces import runs

PRODUCER_STATUS = ("done", "blocked")
PRODUCER_SHARED = ("claim", "note")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    root.add_argument("--version", action="version", version=__version__)
    root.add_argument("--config", default=os.environ.get("TRAJEVO_CONFIG") or "configs/local.yaml")
    root.add_argument("--project", type=Path, default=Path(os.environ.get("TRAJEVO_PROJECT") or "."))
    root.add_argument("--no-open", action="store_true", help="print the desk's Paseo page without opening it")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("setup", help="build images and set up the desk in Paseo")
    web = commands.add_parser("web", help="open the read-only progress dashboard")
    web.add_argument("--port", type=int, default=8787)
    web.add_argument("--no-open", action="store_true")

    def run_command(name: str, help: str, positional: bool = True) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help)
        if positional:
            command.add_argument("run", nargs="?" if os.environ.get("TRAJEVO_RUN") else None, default=os.environ.get("TRAJEVO_RUN"))
        command.add_argument("--take-over", action="store_true", help="act on a run another desk conversation started")
        return command

    new = commands.add_parser("new", help="create a run for a request")
    new.add_argument("run")
    new.add_argument("--prompt", required=True, help="the operator's request, in their words")
    new.add_argument("--input", action="append", default=[], help="a file or directory the request names (repeatable)")
    references = run_command("references", "declare the run's original-task texts, or that there are none")
    group = references.add_mutually_exclusive_group(required=True)
    group.add_argument("--texts", type=Path, help="directory of .txt files, one per original task")
    group.add_argument("--none", action="store_true", help="the inputs hold no original tasks")
    references.add_argument("--reason", required=True, help="what the reference material is, or why there is none")
    plan = run_command("plan", "set the run's directions from a JSON file")
    plan.add_argument("file", type=Path)
    run_command("start", "start or continue the run's producers")
    run_command("supervise", "the supervisor of a run (started by `start`)")
    evaluate = run_command("evaluate", "evaluate a handed-in revision (started by `submit`)")
    evaluate.add_argument("key")
    reused = run_command("hand-in-reused", "hand a reused library task in (started by `supervise`)")
    for name in ("direction", "ident", "name"):
        reused.add_argument(name)
    status = commands.add_parser("status", help="runs, or one run in detail")
    status.add_argument("run", nargs="?", default=os.environ.get("TRAJEVO_RUN"))
    status.add_argument("--json", action="store_true")
    commands.add_parser("events", help="events of this desk conversation's runs not read yet")
    tell = run_command("tell", "guide a direction's assignments, or answer one assignment")
    tell.add_argument("target", help="a direction (guidance for its assignments) or an assignment id")
    tell.add_argument("message")
    end = run_command("end", "end one assignment (one waiting for a decision, or any at work)")
    end.add_argument("assignment")
    end.add_argument("--reason", required=True)
    end.add_argument("--drop-parent", action="store_true", help="derive no more from this derive assignment's parent")
    load = run_command("load", "set how much runs at once")
    load.add_argument("--producers", type=int)
    load.add_argument("--trials", type=int, help="harness trials at once")
    load.add_argument("--harbor", type=int, help="Harbor jobs at once")
    for name in ("submit", "check"):
        command = commands.add_parser(name, help="evaluate a task (it is counted)" if name == "submit" else "try a task without a model")
        command.add_argument("task", type=Path, nargs="?")
        command.add_argument("--run", default=os.environ.get("TRAJEVO_RUN"))
        command.add_argument("--direction", default=os.environ.get("TRAJEVO_DIRECTION"))
        command.add_argument("--environment", type=Path, help="the environment of a harness task (default: environment/ beside tasks/)")
        if name == "check":
            command.add_argument("--ablate", action="store_true", help="also replay the reference without each agent step to find unrequired writes")
            command.add_argument("--replay-only", action="store_true", help="only replay the reference solution and show changed files (skip nop and ablation)")
    for name, help in (("done", "a producer gives its assignment up"), ("blocked", "a producer asks the desk"),
                       ("claim", "a producer says what its new task is about"), ("note", "a producer shares what it learned")):
        command = commands.add_parser(name, help=help)
        command.add_argument("note")
        if name == "claim":
            command.add_argument("--check", action="store_true", help="search similar existing claims without recording a new one")
    bring = run_command("import", help="bring a benchmark's operator problems in as tasks and evaluate them")
    bring.add_argument("direction")
    bring.add_argument("--from", dest="source", required=True, type=Path,
                       help="the seed directory of operator problems (`<id>_<Name>.py` with its cases beside it)")
    bring.add_argument("--image", help="the image its environments are started from (must be approved); "
                                      "defaults to kernel.sandbox.image")
    bring.add_argument("--only", help="comma-separated operator names, instead of the whole directory")
    bring.add_argument("--limit", type=int, help="take only the first N problems")
    bring.add_argument("--levels-file", type=Path,
                       help="existing operator levels as a JSON mapping or seed/level report (default: levels.json in --from)")
    bring.add_argument("--arch", help="target Ascend NPU architecture for pre-screening and instructions "
                                     "(e.g. A2, A3, A5, Ascend910B3); defaults to kernel.target_arch (A2)")
    bring.add_argument("--min-speedup", dest="min_speedup", type=float,
                       help="minimum geomean speedup over torch.compile required in the verifier "
                            "(default: kernel.min_speedup = 1.2; set 0 to disable)")
    bring.add_argument("--screen-only", dest="screen_only", action="store_true",
                       help="only run DAG dedup + architecture screening, without grading or submitting tasks")
    bring.add_argument("--skip-screen", dest="skip_screen", action="store_true",
                       help="skip architecture screening only (missing levels still use the judge)")
    bring.add_argument("--dag-threshold", dest="dag_threshold", type=float,
                       help="PyTorch reference DAG similarity threshold in [0, 1] for pre-LLM deduplication "
                            "(default: kernel.dag_similarity_threshold = 0.85; set 0 to disable)")
    bring.add_argument("--skip-dag-dedup", dest="skip_dag_dedup", action="store_true",
                       help="skip local PyTorch reference DAG similarity deduplication for this import")
    base = commands.add_parser("base", help="a build assignment's Harbor base image")
    base.add_argument("action", choices=["build"])
    run_command("stop", "stop a run")
    run_command("archive", "shrink an ended run to what is worth keeping (see production/archive.py)")
    merge = commands.add_parser("merge", help="the exports of several runs as one dataset, in exports/<name>/")
    merge.add_argument("name")
    merge.add_argument("runs", nargs="+")
    fork = run_command("fork", "a new run with this run's request, references and directions")
    fork.add_argument("new")
    wiki = commands.add_parser("wiki", help="the project's knowledge base")
    wiki.add_argument("--run", default=os.environ.get("TRAJEVO_RUN") or "desk")
    actions = wiki.add_subparsers(dest="action", required=True)
    from trajevo.production.wiki import EDGES, FIELDS
    for kind, fields in FIELDS.items():
        record = actions.add_parser(kind, help=f"record or update a {kind}")
        record.add_argument("slug")
        record.add_argument("--update", action="store_true", help="change an existing entry; evidence is appended")
        for field in fields:
            record.add_argument(f"--{field}")
    link = actions.add_parser("link", help="link two entries")
    link.add_argument("source", help="kind:slug, for example idea:inbox-triage")
    link.add_argument("type", choices=sorted(EDGES))
    link.add_argument("target")
    link.add_argument("--evidence", default="")
    show = actions.add_parser("show", help="print the query pack, or one entry's page")
    show.add_argument("node", nargs="?")
    library = commands.add_parser("library", help="the project's library: earlier runs' references, worlds and tasks")
    shelves = library.add_subparsers(dest="action")
    listing = shelves.add_parser("list", help="every item, newest first (the default)")
    listing.add_argument("--all", action="store_true", help="retired items too")
    shelves.add_parser("show", help="one item and its files").add_argument("id")
    shelves.add_parser("add", help="add what a run made (done when a run ends)").add_argument("run")
    world = shelves.add_parser("add-world", help="add a harness environment made outside a run, as a world")
    world.add_argument("directory", type=Path)
    world.add_argument("name")
    world.add_argument("--note", default="")
    note = shelves.add_parser("note", help="the desk's note on an item")
    note.add_argument("id")
    note.add_argument("text")
    retire = shelves.add_parser("retire", help="keep an item from later runs (it is not deleted)")
    retire.add_argument("id")
    retire.add_argument("reason")
    return root


def agent() -> str | None:
    return os.environ.get("PASEO_AGENT_ID")


def assignment(store: Store | None = None) -> str | None:
    """The current assignment of the producer session running this command. A live session that
    takes a follow-up assignment in the same process reads its active id from `.trajevo/current.json`
    in its original workspace (falling back to `TRAJEVO_ASSIGNMENT`)."""
    base = os.environ.get("TRAJEVO_ASSIGNMENT") or None
    if not base:
        return None
    if store is not None:
        try:
            marker = store.assignment_dir(base) / ".trajevo/current.json"
            if marker.is_file():
                current = read_json(marker).get("assignment")
                if isinstance(current, str) and current in store.assignments():
                    return current
        except (OSError, ValueError, ConfigError):
            pass
    return base


def open_run(project: Path, name: str | None) -> Store:
    if not name:
        raise ConfigError("name the run")
    root = runs.run_root(project.resolve(), name)
    if not (root / "run.json").exists():
        raise ConfigError(f"no run named {name}")
    return Store(root)


def claim(store: Store, take_over: bool) -> None:
    """A run another desk conversation started is left alone unless the operator asked."""
    owner = (store.data.get("desk") or {}).get("agent")
    if owner and agent() and owner != agent() and not take_over:
        raise ConfigError(f"{store.root.name} was started by another desk conversation; ask the user, then pass --take-over")


def owner(config: Config) -> dict | None:
    from trajevo.interfaces.desk import desk_project
    return {"agent": agent(), "project": desk_project(config)} if agent() else None


def producer_place(args: argparse.Namespace, project: Path) -> tuple[Store, str]:
    store = open_run(project, args.run)
    if not args.direction:
        raise ConfigError("name the direction (--direction)")
    store.direction(args.direction)
    return store, args.direction


def task_path(args: argparse.Namespace) -> Path:
    if args.task is None:
        raise ConfigError("name the task directory")
    path = args.task if args.task.is_absolute() else Path.cwd() / args.task
    return path.resolve()


# Commands


def wiki_command(args: argparse.Namespace, config: Config, project: Path) -> int:
    from trajevo.production.wiki import FIELDS, Wiki, WikiError
    try:
        wiki = Wiki(project, config)
        if args.action == "show":
            nodes, edges = wiki.model(pending_run=args.run)
            if args.node and args.node not in nodes:
                raise WikiError(f"unknown node {args.node}")
            if not args.node:
                wiki.regenerate()
            print(wiki.page(args.node, nodes, edges) if args.node else wiki.pack(pending_run=args.run))
            return 0
        if args.action == "link":
            wiki.link(args.source, args.target, args.type, run=args.run, evidence=args.evidence)
        else:
            fields = {name: getattr(args, name) for name in FIELDS[args.action] if getattr(args, name) is not None}
            wiki.record(args.action, args.slug, fields, run=args.run, update=args.update)
        print(wiki.pack(pending_run=args.run))
        return 0
    except (WikiError, ConfigError) as exc:
        print(f"trajevo wiki: {exc}", file=sys.stderr)
        return 2


def library_command(args: argparse.Namespace, project: Path) -> dict:
    from trajevo.production.library import Library
    library = Library(project)
    if args.action == "show":
        return library.show(args.id)
    if args.action == "add":
        return library.add(runs.run_root(project, args.run))
    if args.action == "add-world":
        return library.add_world(args.directory, args.name, args.note)
    if args.action == "note":
        return library.note(args.id, args.text)
    if args.action == "retire":
        return library.retire(args.id, args.reason)
    return {"library": str(library.root), "items": library.listing(retired=getattr(args, "all", False))}


def status_of(store: Store, config: Config, direction: str | None = None) -> dict:
    from trajevo.production import ledger
    from trajevo.production import reuse
    from trajevo.production.assignments import bases, cap, coverage, lineage, made, parents_wanted, pool, shared_summary
    store.reload()
    good, problems = ledger.trusted(store)
    members = pool(store, good)
    work = store.assignments()
    submissions = store.submissions()
    now = time.time()
    directions = []
    for item in store.directions():
        if direction and item["id"] != direction:
            continue
        mine = [(key, sub) for key, sub in submissions.items() if sub["direction"] == item["id"]]
        tasks = [a for a in store.assignments().values() if a["direction"] == item["id"]]
        own = made(store, members.get(item["id"], []))
        directions.append({
            "id": item["id"], "count": item["count"], "cap": cap(item, config), "accepted_tasks": len(own),
            "paused": (store.data.get("paused") or {}).get(item["id"], {}).get("reason"),
            "saturated": (store.data.get("saturated") or {}).get(item["id"], {}).get("reason"),
            "accepted": [sub["task"] for _, sub in own],
            "parents": {"accepted": sum(lineage(store, key, work, submissions)[1] == 0 for key, _ in own),
                        "wanted": parents_wanted(item)},
            **({"world": item["world"]} if item.get("world") else {}),
            **({"seeds": {"named": len(item["seeds"]), "accepted": len(members.get(item["id"], [])) - len(own)}}
               if item.get("seeds") else {}),
            **({"reuse": reuse.progress(store, item["id"])} if item.get("reuse") else {}),
            "tool_coverage": coverage(store, item["id"], members.get(item["id"], [])),
            "summary_withheld": shared_summary(store, config, item["id"])[1],
            "base_images": [base["tag"] for base in bases(store, item["id"])],
            "submissions": {status: sum(sub.get("status") == status for _, sub in mine)
                            for status in ("accepted", "rejected", "unscored", "evaluating")},
            "assignments": {status: sum(a["status"] == status for a in tasks)
                            for status in ("running", "blocked", "evaluating", "accepted", "unfinished", "cancelled")},
            "live": [{"id": a["id"], "kind": a["kind"], "parent": a.get("parent_task") or a.get("seed"),
                      "status": "waiting for the desk's decision" if a.get("deciding") else a["status"],
                      "minutes_left": round((a.get("deadline", now) - now) / 60), "note": a.get("note")}
                     for a in tasks if a["status"] in ("running", "blocked", "evaluating")],
            "recent": [{"task": sub["task"], "assignment": sub.get("assignment"), "status": sub.get("status"),
                        "report": f"evidence/evaluations/{key}/report.json"} for key, sub in mine[-8:]]})
    summary_path = store.layout.export / "summary.json"
    summary_data = read_json(summary_path) if summary_path.is_file() else None
    usage = store.layout.usage
    from trajevo.interfaces.digest import demand
    return {"run": store.root.name, "status": store.data["status"], "active": runs.active(store),
            "elapsed_min": round(runs.elapsed(store) / 60), "target": store.target(),
            "accepted_tasks": sum(len(made(store, items)) for items in members.values()),
            "load": store.load(config),
            # The machine and the places are the desk's to judge; a producer asking about its direction skips them.
            **({} if assignment() else {"waiting_for_places": demand(store, config), "machine": machine(store, config)}),
            "directions": directions, "ledger_problems": problems,
            "trajectories": summary_data.get("n_trajectories", 0) if summary_data else 0,
            **({"data": data_profile(summary_data["profile"])} if summary_data and summary_data.get("profile") else {}),
            "usage": {role: {"calls": row["calls"], "errors": row["errors"], "output_tokens": row["usage"].get("output_tokens")}
                      for role, row in (read_json(usage)["roles"].items() if usage.exists() else [])}}


def data_profile(profile: dict) -> dict:
    """The export's profile, short: where the records come from and each spread's median, mean, p90 and max."""
    return {"sources": profile["sources"],
            **{name: {key: found[key] for key in ("median", "mean", "p90", "max") if key in found}
               for name, found in profile["spreads"].items() if found}}


def machine(store: Store, config: Config) -> dict:
    """What the desk judges the load from."""
    import subprocess
    from trajevo.core.process import host_commit_gb, host_memory_gb
    from trajevo.core.slots import busy, queued
    load = store.load(config)
    result: dict = {"trials_running": busy(store.layout.slots, "trial", load["trials"]),
                    # Every Harbor job waits here, whichever kind of environment it starts.
                    "harbor_queue": queued(store.layout.slots, "harbor", load["harbor"])}
    if memory := host_memory_gb():
        result.update(host_memory_free_gb=memory[0], host_memory_gb=memory[1])
    if commit := host_commit_gb():
        result.update(host_commit_free_gb=commit[0], host_commit_limit_gb=commit[1])
    try:
        info = subprocess.run(["docker", "info", "--format", "{{.MemTotal}} {{.NCPU}}"], capture_output=True, text=True, timeout=20)
        memory, cpus = info.stdout.split()
        stats = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}} {{.CPUPerc}}"],
                               capture_output=True, text=True, timeout=60)
        result.update(docker_memory_gb=round(int(memory) / 2**30, 1), docker_cpus=int(cpus),
                      containers=[line for line in stats.stdout.splitlines() if store.data["id"] in line][:20])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        result["docker"] = f"unavailable: {exc}"
    log = store.layout.supervisor_log
    if log.is_file():
        with log.open("rb") as fh:
            size = fh.seek(0, 2)
            fh.seek(max(0, size - 65536))
            tail = fh.read().decode("utf-8", errors="replace").splitlines()[-200:]
        result["recent_errors"] = [line for line in tail if "Error" in line or "did not answer" in line][-5:]
    return result


def events_command() -> dict:
    from trajevo.interfaces.notify import acknowledge, acknowledged, journal
    me = agent()
    if not me:
        raise ConfigError("events belong to a desk conversation (PASEO_AGENT_ID is not set)")
    found = []
    for store in runs.runs(Path(os.environ.get("TRAJEVO_PROJECT") or ".").resolve()):
        seen = acknowledged(store.root, me)
        new = [event for event in journal(store.root, me) if event["seq"] > seen]
        if new:
            found += new
            acknowledge(store.root, me, new[-1]["seq"])
    return {"events": [{"run": event["run"], "kind": event["kind"], "text": event["text"],
                        "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(event["ts"]))} for event in found]}


async def supervise(store: Store, config: Config, config_path: Path) -> dict:
    from trajevo.agents.deployment import stop
    from trajevo.interfaces.notify import Notifier
    from trajevo.production.submit import evaluating
    from trajevo.production.supervisor import Supervisor, session_env
    notifier = Notifier(store, config) if (store.data.get("desk") or {}).get("agent") else None
    from trajevo.interfaces.desk import trajevo_command
    command = trajevo_command()
    env = session_env(str(store.root.parent.parent), str(config_path.resolve()))
    try:
        with store.lock():
            store.reload()
            store.check_config(config)
            store.data.update(config=config.public(), config_sha256=config.fingerprint())
            store.save()
            watching = asyncio.create_task(notifier.watch()) if notifier else None
            if notifier:
                notifier.store = store
            try:
                summary = await Supervisor(store, config, command, env).run()
            except BaseException:
                store.data["status"] = "interrupted"
                store.save()
                raise
            finally:
                if watching:
                    watching.cancel()
                    with suppress(asyncio.CancelledError, Exception):
                        await watching
                if not evaluating(store):
                    with suppress(Exception):
                        await stop(store)
                if notifier:
                    notifier.scan()
            return {"status": store.data["status"], **summary}
    finally:
        runs.finish_launch(store)
        if notifier:
            await notifier.finish()


async def check_harbor(store: Store, config: Config, task: Path, target: Path) -> dict:
    """Unscored try of a Harbor task: its reference passes and doing nothing fails, as native Harbor
    jobs on a copy of the task. Nothing of it reaches the run's submissions or ledger."""
    from trajevo.core.fsutil import copy_tree
    from trajevo.core.slots import slot
    from trajevo.evaluation.harbor import validate_task
    from trajevo.production.assignments import bases, ensure_bases
    from trajevo.production.submit import Submission
    submission = Submission(store, config)
    if problems := await submission.harbor.lint(task):
        return {"problems": ["harbor lint: " + problem for problem in problems]}
    validate_task(task, config, {item["tag"] for item in bases(store)})
    await ensure_bases(store, task)
    copy_tree(task, target / "task")
    await submission.gateway()
    await submission.harbor.preflight()
    problems, results = [], {}
    for name in ("oracle", "nop"):
        async with slot(store.layout.slots, "harbor", lambda: store.load(config)["harbor"]):
            results[name] = await submission.harbor.job(target.name, target / "task", name, root=target)
    oracle, nop = results["oracle"], results["nop"]
    output = Path(oracle.get("trial") or "") / "verifier/test-stdout.txt"
    if not oracle.get("graded"):
        problems.append(f"the reference could not be judged: {oracle.get('problem') or oracle.get('exception')}")
    elif not oracle.get("passed"):
        problems.append("the reference fails its verifier" + (":\n" + output.read_text(encoding="utf-8", errors="replace")[-1500:]
                                                              if output.is_file() else ""))
    if not nop.get("graded"):
        problems.append(f"doing nothing could not be judged: {nop.get('problem') or nop.get('exception')}")
    elif nop.get("passed"):
        problems.append("doing nothing passes: the verifier does not require the work")
    return {"problems": problems, "evidence": str(target)}


async def base_command(project: Path) -> dict:
    """Build the direction's `base/` into the run's own base image, frozen beside its build context."""
    from trajevo.core.fsutil import write_json
    from trajevo.core.process import run
    from trajevo.core.state import freeze
    me = assignment()
    store = open_run(project, os.environ.get("TRAJEVO_RUN"))
    item = store.assignments().get(me or "")
    if not item or item["kind"] != "build":
        raise ConfigError("`base build` is for build assignments (TRAJEVO_ASSIGNMENT names one)")
    source = store.workspace(item["direction"]) / "base"
    if not (source / "Dockerfile").is_file():
        raise ConfigError(f"{source} has no Dockerfile")
    digest, frozen = freeze(source, store.layout.bases, lambda content: content[:12])
    tag = f"trajevo-base-{store.data['id']}-{item['direction']}:{digest[:12]}"
    record = frozen.parent / f"{frozen.name}-{item['direction']}.json"
    if not record.exists():
        log = store.layout.builds / f"{digest[:12]}-{item['direction']}.log"
        await run(["docker", "build", "-t", tag, "--label", f"trajevo.run={store.data['id']}", str(frozen)], timeout=3600, log=log)
        # Written beside the context, outside the digest: it names the image the context built.
        write_json(record, {"tag": tag, "direction": item["direction"], "digest": digest,
                                                           "assignment": me, "built_at": time.time()})
    return {"tag": tag, "context": str(frozen)}


def _prune_checks(checks_dir: Path, keep: int = 8, active_dir: Path | None = None) -> None:
    """Keep only the newest `keep` completed scratch check directories so Windows NTFS does not
    accumulate hundreds of thousands of small files during a long run. Never removes a directory
    still held by a concurrent `trajevo check` (marked by `.active.lock`)."""
    from trajevo.core.fsutil import remove_tree
    if not checks_dir.is_dir():
        return
    dirs = []
    for d in checks_dir.iterdir():
        if not d.is_dir() or (active_dir is not None and d == active_dir):
            continue
        try:
            dirs.append((d.stat().st_mtime, d))
        except OSError:
            continue
    dirs.sort(key=lambda pair: pair[0], reverse=True)
    for _, old in dirs[keep:]:
        lock_file = old / ".active.lock"
        if lock_file.exists():
            lock = FileLock(str(lock_file), timeout=0)
            try:
                lock.acquire()
            except LockTimeout:
                continue  # another check process is still using this directory
            lock.release()
        remove_tree(old)


async def check_command(args: argparse.Namespace, config: Config, project: Path) -> dict:
    from trajevo.agents.deployment import Deployment
    from trajevo.harness.package import load_environment, load_task, selftests
    from trajevo.harness.trial import Trials
    store, direction = producer_place(args, project)
    trials = Trials(store, config, Deployment(store, config))
    target = store.layout.checks / f"{direction}-{time.time_ns()}"
    target.mkdir(parents=True, exist_ok=True)
    active_lock = FileLock(str(target / ".active.lock"), timeout=0)
    active_lock.acquire()
    from trajevo.production.assignments import environment_for
    try:
        if args.task is None:
            environment = (args.environment or environment_for(store, assignment(store), direction, store.workspace(direction) / "tasks/x")).resolve()
            data = load_environment(environment)
            frozen = store.environment(environment)[1]
            tools = await trials.tools(frozen, data)
            problems = await trials.selftests(frozen, data, selftests(frozen), target)
            return {"problems": problems, "tools": {side: [tool["name"] for tool in items] for side, items in tools.items()}}
        task = task_path(args)
        if (task / "task.toml").is_file():
            return await check_harbor(store, config, task, target)
        environment = (args.environment or environment_for(store, assignment(store), direction, task)).resolve()
        data = load_environment(environment)
        settings = load_task(task, environment, data, config)
        frozen = store.environment(environment)[1]
        from trajevo.harness.package import check_tools
        check_tools(task, settings, await trials.tools(frozen, data))
        if getattr(args, "replay_only", False):
            out = await trials.replay_only(task, frozen, data, settings, target)
            return {**out, "evidence": str(target)}
        problems = await trials.check(task, frozen, data, settings, target)
        if problems:
            return {"problems": problems, "evidence": str(target)}
        if getattr(args, "ablate", False):
            from trajevo.production.submit import ablation_lines
            found = await trials.ablation(task, frozen, data, settings, target / "replay" / "out", target / "ablation")
            return {"problems": [], "advice": [line.removeprefix("- ") for line in ablation_lines(found)], "evidence": str(target)}
        return {"problems": [], "advice": [], "evidence": str(target)}
    finally:
        active_lock.release()
        (target / ".active.lock").unlink(missing_ok=True)
        _prune_checks(store.layout.checks, active_dir=target)


async def submit_command(args: argparse.Namespace, config: Config, config_path: Path, project: Path) -> int:
    from trajevo.production.submit import Submission, spawn, wait
    store, direction = producer_place(args, project)
    submission = Submission(store, config)
    key, _, _ = await submission.hand_in(direction, task_path(args), args.environment, assignment(store))
    report = submission.finished(key)
    if report is None:
        report = await wait(store, key, spawn(store, key, config_path, project))
    print(report["text"])
    return 0 if report["status"] in ("accepted", "rejected") else 3


def producer_command(args: argparse.Namespace, project: Path) -> dict:
    name = os.environ.get("TRAJEVO_RUN")
    if not os.environ.get("TRAJEVO_ASSIGNMENT"):
        raise ConfigError(f"`{args.command}` is for producer sessions (TRAJEVO_ASSIGNMENT is not set)")
    store = open_run(project, name)
    me = assignment(store)
    if not me:
        raise ConfigError(f"`{args.command}` is for producer sessions (TRAJEVO_ASSIGNMENT is not set)")
    text = " ".join(args.note.split())[:2000]
    if not text:
        raise ConfigError("say it in a few words")
    if args.command in PRODUCER_STATUS:
        write_json(store.assignment_dir(me) / ".trajevo/status.json", {"status": args.command, "note": text, "at": time.time()})
        return {"status": args.command, "assignment": me}
    shared = store.workspace(store.assignments()[me]["direction"]) / ("claims.md" if args.command == "claim" else "notes.md")
    if args.command == "claim" and getattr(args, "check", False):
        import re
        existing = [line for line in shared.read_text(encoding="utf-8").splitlines() if line.startswith("- ")] if shared.is_file() else []
        words = {w for w in re.findall(r"[a-z0-9_-]{3,}", text.lower())}
        scored = []
        for line in existing:
            lw = {w for w in re.findall(r"[a-z0-9_-]{3,}", line.lower())}
            overlap = len(words & lw) / max(len(words), 1)
            if overlap > 0:
                scored.append((overlap, line))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return {"query": text, "total_claims": len(existing),
                "closest": [line for _, line in scored[:12]], "recent": existing[-10:]}
    runs.append_shared(shared, f"- [{me}] {text}")
    if args.command == "claim":
        others = [line for line in shared.read_text(encoding="utf-8").splitlines() if line.startswith("- ") and f"[{me}]" not in line]
        return {"recorded": str(shared), "claims_of_others": others[-30:]}
    return {"recorded": str(shared)}


async def dispatch(args: argparse.Namespace) -> dict | int:
    project = args.project.resolve()
    if args.command == "web":
        from trajevo.interfaces.web import serve
        await serve(project, args.port, not args.no_open)
        return {}
    config_path = Path(args.config)
    config = load_config(config_path)
    if args.command is None:
        import webbrowser
        from trajevo.interfaces.desk import link
        page = link(config)
        if not page:
            raise ConfigError("the desk is not set up yet: run `trajevo setup` first")
        print(f"TrajEvo desk: {page}", flush=True)
        if not args.no_open:
            await asyncio.to_thread(webbrowser.open, page)
        return {}
    if args.command == "setup":
        from trajevo.agents.deployment import setup
        from trajevo.interfaces.desk import setup_desk
        return {**await setup(config), "desk": await setup_desk(project, config_path, config)}
    if args.command == "import":
        from trajevo.production.kernel import import_tasks
        store = open_run(project, args.run)
        claim(store, args.take_over)
        only = [name.strip() for name in args.only.split(",") if name.strip()] if args.only else None
        return await import_tasks(store, config, args.direction, args.source.expanduser().resolve(),
                                  args.image, only, args.limit,
                                  target_arch=args.arch, min_speedup=args.min_speedup,
                                  screen_only=args.screen_only, skip_screen=args.skip_screen,
                                  levels_file=args.levels_file.expanduser() if args.levels_file else None,
                                  dag_threshold=args.dag_threshold, skip_dag_dedup=args.skip_dag_dedup)
    if args.command == "wiki":
        return wiki_command(args, config, project)
    if args.command == "library":
        return library_command(args, project)
    if args.command == "events":
        return events_command()
    if args.command == "new":
        inputs = [str(Path(item).expanduser().resolve()) for item in args.input]
        for item in inputs:
            if not Path(item).exists():
                raise ConfigError(f"input does not exist: {item}")
        store = Store.create(runs.run_root(project, args.run), config, args.prompt, inputs)
        if agent():
            store.update(desk=owner(config))
        return {"run": args.run, "out": str(store.root), "next": "write the reference texts and `trajevo references`, then `trajevo plan`"}
    if args.command == "status" and not args.run:
        return {"runs": [{"run": store.root.name, "status": store.data["status"], "active": runs.active(store),
                          "this_conversation": not agent() or (store.data.get("desk") or {}).get("agent") == agent(),
                          "created": time.strftime("%Y-%m-%d %H:%M", time.localtime(store.data["created_at"]))}
                         for store in runs.runs(project)]}
    if args.command == "status":
        return status_of(open_run(project, args.run), config, os.environ.get("TRAJEVO_DIRECTION"))
    if args.command == "base":
        return await base_command(project)
    if args.command == "merge":
        from trajevo.production.merge import merge
        return await asyncio.to_thread(merge, project, args.name, args.runs, config)
    if args.command == "check":
        return await check_command(args, config, project)
    if args.command == "submit":
        return await submit_command(args, config, config_path, project)
    if args.command in PRODUCER_STATUS + PRODUCER_SHARED:
        return producer_command(args, project)
    store = open_run(project, args.run)
    if args.command == "supervise":
        return await supervise(store, config, config_path)
    if args.command == "evaluate":
        from trajevo.production.submit import Submission, finish_evaluator
        try:
            report = await Submission(store, config).resume(args.key)
        finally:
            finish_evaluator(store, args.key)
        return {"status": report["status"], "key": args.key}
    if args.command == "hand-in-reused":
        from trajevo.production import reuse
        from trajevo.production.submit import finish_job
        try:
            return await reuse.run_job(store, config, args.direction, args.ident, args.name, config_path, project)
        finally:
            finish_job(reuse.job_record(store, args.ident))
    claim(store, args.take_over)
    if args.command == "references":
        from trajevo.production.references import declare
        return declare(store, config, None if args.none else args.texts, args.reason)
    if args.command == "plan":
        from trajevo.production.directions import plan
        directions, notes = plan(store, read_json(args.file))
        return {"target": store.target(), "directions": directions, **({"library": notes} if notes else {})}
    if args.command == "start":
        if runs.active(store):
            return {"status": "already active", "run": store.root.name}
        runs.launch(store, config_path, owner=owner(config))
        return {"status": "started", "run": store.root.name}
    if args.command == "tell":
        runs.tell(store, args.target, args.message)
        started = False
        if not runs.active(store) and store.data["status"] not in ("new", "stopped", "completed"):
            # The message wakes the run up; its events still go to the conversation that started it.
            runs.launch(store, config_path, owner=store.data.get("desk") or owner(config))
            started = True
        return {"queued": True, "run_started": started}
    if args.command == "end":
        item = store.assignments().get(args.assignment)
        if item is None or item["status"] not in ("running", "blocked"):
            raise ConfigError(f"{args.assignment} is not an assignment at work or waiting in {store.root.name}")
        from trajevo.production.assignments import decision_path
        write_json(decision_path(store, args.assignment), {"reason": " ".join(args.reason.split())[:300],
                                                           "drop_parent": args.drop_parent, "at": time.time()})
        return {"ending": args.assignment, "drop_parent": args.drop_parent and bool(item.get("parent")),
                "note": "the supervisor ends it at its next round"}
    if args.command == "load":
        return {"load": store.set_load(config, producers=args.producers, trials=args.trials, harbor=args.harbor),
                "machine": machine(store, config)}
    if args.command == "stop":
        return await runs.stop(store.root)
    if args.command == "archive":
        from trajevo.production.archive import archive
        return archive(store, runs.active(store))
    if args.command == "fork":
        forked = runs.fork(store, runs.run_root(project, args.new), config)
        if agent():
            forked.update(desk=owner(config))
        return {"run": args.new, "out": str(forked.root)}
    raise ConfigError(f"unknown command {args.command}")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = asyncio.run(dispatch(args))
    except KeyboardInterrupt:
        print("Interrupted; evidence is kept. Submitting the same task again continues it.", file=sys.stderr)
        return 130
    except (Exception, LockTimeout) as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    if isinstance(result, int):
        return result
    if result:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if isinstance(result, dict) and result.get("status") in ("incomplete", "interrupted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
