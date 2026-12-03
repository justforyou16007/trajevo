"""Operations on runs, shared by the CLI and the read-only dashboard.

`launch` runs a run's supervisor (`trajevo supervise`) detached, so it outlives the desk's command;
budgets, evidence reuse and interruption recovery stay where they are implemented."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
import time

from filelock import FileLock, Timeout as LockTimeout

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, is_link, read_json, write_json
from trajevo.core.process import detached_process, host_env, process_alive, process_created
from trajevo.core.secrets import redact as redact_run
from trajevo.core.state import Store
from trajevo.agents.threads import Thread, user_body

RUNS = "runs"
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class RunBusy(ConfigError):
    """The run is already being worked on by another TrajEvo process."""


def run_root(project: Path, name: str) -> Path:
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ConfigError("run names use lowercase letters, digits, '.', '_' and '-' (at most 64)")
    return project / RUNS / name


def runs(project: Path) -> list[Store]:
    found = []
    for path in sorted((project / RUNS).glob("*/run.json")):
        if not is_link(path.parent):
            try:
                found.append(Store(path.parent))
            except (OSError, ValueError, KeyError, ConfigError):
                pass  # half-written directories, and runs of another format, are not runs this version can open
    return found


def redact(store: Store, text: str) -> str:
    """Remove every credential this run issued or holds from text shown outside it."""
    return redact_run(store.root, text)


def public_path(store: Store, value: str) -> Path:
    """A path inside the run that may be shown: never private, hidden, linked or outside it."""
    path = store.root / value
    resolved = path.resolve()
    if not resolved.is_relative_to(store.root) or resolved.is_relative_to(store.layout.private):
        raise PermissionError("private or external paths are not served")
    if any(is_link(parent) for parent in (path, *path.parents) if parent.is_relative_to(store.root)):
        raise PermissionError("linked paths are not served")
    if any(part.startswith(".") for part in Path(value).parts):
        raise PermissionError("hidden paths are not served")
    return resolved


def active(store: Store) -> bool:
    """Whether a supervisor works on this run, including one launched but not yet locked in."""
    launched = store.layout.launch
    if launched.exists():
        state = read_json(launched)
        # A finished process may still be passing its last events to the desk; the run is free then.
        if state.get("running", True) and state.get("pid") and process_alive(state["pid"], state.get("created")):
            return True
    try:
        with store.lock():
            return False
    except LockTimeout:
        return True


def launch(store: Store, config_path: Path, owner: dict | None = None) -> None:
    """Run the supervisor of this run in a detached process that outlives its caller. `owner`
    (`{"agent", "project"}`) is the desk conversation that asked: the run reports its events there."""
    config_path = Path(config_path).resolve()
    from trajevo.core.config import load_config
    config = load_config(config_path)
    store.check_config(config)
    if not store.directions():
        raise ConfigError("the run has no directions yet: `trajevo plan` first")
    if not store.references():
        raise ConfigError("the run's references are not declared yet: `trajevo references` first")
    try:
        guard = FileLock(str(store.layout.lock("launch")), timeout=0)
        guard.acquire()
    except LockTimeout:
        raise RunBusy("this run is already being started") from None
    # One launch at a time per project, so two cannot both pass the limit on producing runs.
    place = FileLock(str(store.root.parent / ".launch.lock"), timeout=30)
    try:
        place.acquire()
        if active(store):
            raise RunBusy("this run is already active")
        others = [other.root.name for other in runs(store.root.parent.parent) if other.root != store.root and active(other)]
        if len(others) >= config.paseo.max_runs:
            raise RunBusy(f"{', '.join(others)} is producing and paseo.max_runs is {config.paseo.max_runs}; "
                          "start this run once that one ended")
        if owner:
            store.update(desk=owner)  # events from now on go to this conversation
        store.layout.stop.unlink(missing_ok=True)
        argv = [sys.executable, "-u", "-m", "trajevo.cli", "--config", str(config_path), "--project", str(store.root.parent.parent),
                "supervise", store.root.name]
        launched_at = str(time.time())
        log = store.layout.supervisor_log
        log.parent.mkdir(exist_ok=True)
        record = store.layout.launch
        record.parent.mkdir(exist_ok=True)
        # Published before the process exists, so even a process that finishes at once finds its own record.
        write_json(record, {"pid": None, "running": True, "launched_at": launched_at, "started_at": time.time(),
                            "elapsed_at_start": store.data.get("elapsed_s", 0)})
        with log.open("ab", buffering=0) as stream:
            stream.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
            child = subprocess.Popen(argv, cwd=store.data["cwd"],
                                     env=host_env({"PYTHONUNBUFFERED": "1", "TRAJEVO_LAUNCHED_AT": launched_at}),
                                     stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT, **detached_process())
        with launch_lock(store):
            write_json(record, {**read_json(record), "pid": child.pid, "created": process_created(child.pid)})
    except LockTimeout:
        raise RunBusy("another run is being started; try again") from None
    finally:
        if place.is_locked:
            place.release()
        guard.release()


def launch_lock(store: Store) -> FileLock:
    """Serializes the launcher adding the process id and the process marking itself finished."""
    return FileLock(str(store.layout.lock("launch-record")), timeout=10)


def finish_launch(store: Store) -> None:
    """Called by a launched supervisor when its work on the run is done, before it lingers to pass
    the last events to the desk: the run can be continued right away."""
    launched = store.layout.launch
    if os.environ.get("TRAJEVO_LAUNCHED_AT") and launched.exists():
        with launch_lock(store):
            state = read_json(launched)
            if state.get("running") and state.get("launched_at") == os.environ["TRAJEVO_LAUNCHED_AT"]:
                write_json(launched, {**state, "running": False})


def fork(source: Store, out: Path, config: Config) -> Store:
    """A new run with the request, references and directions of another; nothing else is shared."""
    store = Store.create(out, config, source.data["prompt"], source.data.get("inputs"))
    store.data["cwd"] = source.data["cwd"]
    store.data["forked_from"] = {"id": source.data["id"], "out": str(source.root)}
    store.save()
    if source.layout.references.is_dir():
        copy_tree(source.layout.references, store.layout.references, exclude=(".index",))
    if source.layout.directions.is_file():
        write_json(store.layout.directions, source.directions())
    return store


def append_shared(path: Path, line: str) -> None:
    """Append one line to a file several sessions write (notes, claims, guidance)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path.with_name(f".{path.name}.lock")), timeout=30):
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line.rstrip("\n") + "\n")


def tell(store: Store, target: str, text: str) -> list[str]:
    """A desk message. To an assignment: delivered when its session is idle (and it wakes a blocked
    one). To a direction: added to its guidance, which every later assignment reads, and delivered
    to its assignments at work now. Returns the assignments it went to."""
    body = user_body(redact(store, text))
    work = store.assignments()
    if target in work:
        host_id = work[target].get("session_host") or target
        Thread(store.root, host_id).queue("user", body, 1)
        return [target]
    store.direction(target)
    append_shared(store.workspace(target) / "guidance.md", f"- {time.strftime('%Y-%m-%d %H:%M')}: {redact(store, text).strip()}")
    live = [name for name, item in work.items() if item["direction"] == target and item["status"] in ("running", "blocked")]
    seen_hosts: set[str] = set()
    for name in live:
        host_id = work[name].get("session_host") or name
        if host_id not in seen_hosts:
            seen_hosts.add(host_id)
            Thread(store.root, host_id).queue("user", body, 1)
    return live


async def stop(root: Path) -> dict:
    """Stop a run. If its supervisor holds the lock it is asked to finish; otherwise sessions,
    containers and evaluations still running are ended now."""
    from trajevo.agents.deployment import stop as remove
    store = Store(root)
    marker = store.layout.stop
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    try:
        with store.lock():
            store.reload()
            store.data["status"] = "stopped"
            store.save()
            await remove(store, terminate_evaluations=True)
    except LockTimeout:
        return {"status": "stop_requested", "out": str(store.root)}
    return {"status": "stopped", "out": str(store.root)}


def elapsed(store: Store) -> float:
    launched = store.layout.launch
    seconds = store.data.get("elapsed_s", 0)
    if launched.exists() and active(store):
        state = read_json(launched)
        seconds = max(seconds, state.get("elapsed_at_start", 0) + time.time() - state.get("started_at", time.time()))
    return seconds
