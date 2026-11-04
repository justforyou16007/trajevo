"""Operations on production runs, shared by the desk's MCP tools, the CLI and the read-only dashboard.

Every paid action goes through `launch`, which runs `trajevo start` detached, so budgets, evidence
reuse and interruption recovery stay where they are implemented: in the pipeline itself.
"""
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
                pass  # older formats and half-written directories are not runs this version can open
    return found


def redact(store: Store, text: str) -> str:
    """Remove every credential this run issued or holds from text shown outside it."""
    return redact_run(store.root, text)


def public_path(store: Store, value: str) -> Path:
    """A path inside the run that may be shown: never private, hidden, linked or outside it."""
    path = store.root / value
    resolved = path.resolve()
    if not resolved.is_relative_to(store.root) or resolved.is_relative_to(store.root / "private"):
        raise PermissionError("private or external paths are not served")
    if any(is_link(parent) for parent in (path, *path.parents) if parent.is_relative_to(store.root)):
        raise PermissionError("linked paths are not served")
    if any(part.startswith(".") for part in Path(value).parts):
        raise PermissionError("hidden paths are not served")
    return resolved


def active(store: Store) -> bool:
    """Whether a TrajEvo process works on this run, including one launched but not yet locked in."""
    launched = store.root / "private/launch.json"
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


def producing(store: Store) -> bool:
    """A production launch reserves its place before its child persists the target."""
    if store.data["target"] is not None:
        return True
    record = store.root / "private/launch.json"
    return record.is_file() and read_json(record).get("producing", False) is True


def launch(store: Store, config_path: Path, *extra: str, owner: dict | None = None) -> None:
    """Run `trajevo start` for this run in a detached process that outlives its caller. `owner`
    (`{"agent", "project"}`) is the desk conversation that asked: the run reports its events there."""
    config_path = Path(config_path).resolve()
    from trajevo.core.config import load_config
    config = load_config(config_path)
    store.check_config(config)
    try:
        guard = FileLock(str(store.root / ".launch.lock"), timeout=0)
        guard.acquire()
    except LockTimeout:
        raise RunBusy("this run is already being started") from None
    # One launch at a time per project, so two cannot both pass the limit on producing runs.
    place = FileLock(str(store.root.parent / ".launch.lock"), timeout=30)
    try:
        place.acquire()
        if active(store):
            raise RunBusy("this run is already active")
        production = store.data["target"] is not None or "--target" in extra
        if production:  # an analysis needs no authors or trials
            others = [other.root.name for other in runs(store.root.parent.parent)
                      if other.root != store.root and active(other) and producing(other)]
            if len(others) >= config.paseo.max_runs:
                raise RunBusy(f"{', '.join(others)} is producing and paseo.max_runs is {config.paseo.max_runs}; "
                              "start this run once that one ended")
        if owner:
            store = Store(store.root)  # nothing works on the run now: this copy is current
            store.data["desk"] = owner  # events from now on go to this conversation
            store.save()
        argv = [sys.executable, "-u", "-m", "trajevo.cli", "start", "--config", str(config_path), "--out", str(store.root), *extra]
        launched_at = str(time.time())
        log = store.root / "private/console.log"
        log.parent.mkdir(exist_ok=True)
        record = store.root / "private/launch.json"
        # Published before the process exists, so even a process that finishes at once finds its own record.
        write_json(record, {"pid": None, "running": True, "producing": production, "launched_at": launched_at,
                            "started_at": time.time(), "elapsed_at_start": store.data.get("elapsed_s", 0)})
        with log.open("ab", buffering=0) as stream:
            stream.write(f"\n--- start {' '.join(extra)} {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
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
    return FileLock(str(store.root / "private/launch.json.lock"), timeout=10)


def finish_launch(store: Store) -> None:
    """Called by a launched process when its work on the run is done, before it lingers to pass the
    last events to the desk: the run can be continued right away."""
    launched = store.root / "private/launch.json"
    if os.environ.get("TRAJEVO_LAUNCHED_AT") and launched.exists():
        with launch_lock(store):
            state = read_json(launched)
            if state.get("running") and state.get("launched_at") == os.environ["TRAJEVO_LAUNCHED_AT"]:
                write_json(launched, {**state, "running": False})


def fork(source: Store, out: Path, config: Config, target: int | None) -> Store:
    from trajevo.production.prepare import fork_analysis
    store = Store.create(out, config, source.data["prompt"], target)
    store.data["cwd"] = source.data["cwd"]
    store.save()
    fork_analysis(source, store)
    return store


def create_evaluation(out: Path, config: Config, task: Path, target: int, *, user: bool = False,
                      persona: str | None = None) -> Store:
    """A run that evaluates one existing Harbor task instead of producing tasks with authors."""
    if not task.is_dir() or is_link(task) or not (task / "task.toml").is_file():
        raise ConfigError("the task must be a Harbor task directory containing task.toml")
    store = Store.create(out, config, str(task.resolve()), target)
    store.data["mode"] = "evaluate"
    store.data["evaluation_request"] = {"task": "task", "simulated_user": user, "persona": persona}
    store.save()
    copy_tree(task.resolve(), store.root / "work/manual/task")
    return store


def tell(store: Store, actor_id: str, text: str) -> None:
    """Queue an operator message for an agent; it is delivered when the agent is idle."""
    actor = store.data["actors"].get(actor_id)
    if actor is None:
        raise ConfigError(f"no agent {actor_id} in this run")
    Thread(store.root, actor_id).queue("user", user_body(redact(store, text)), actor.get("epoch", 1))


async def stop(root: Path) -> dict:
    """Stop a run. If its process holds the lock it is asked to finish; otherwise this is the hard
    stop: evaluations left in the background end now, unscored, and continuing retries them."""
    from trajevo.agents.deployment import stop as remove
    store = Store(root)
    marker = store.root / "private/stop"
    marker.parent.mkdir(exist_ok=True)
    marker.touch()
    try:
        with store.lock():
            for submission in store.data["submissions"].values():
                if submission.get("status") == "evaluating":
                    submission.update(status="infrastructure_error",
                                      error="stopped by the operator during evaluation; continuing the run retries it")
            store.data["status"] = "stopped"
            store.save()
            await remove(store, terminate_evaluations=True)
    except LockTimeout:
        return {"status": "stop_requested", "out": str(store.root)}
    return {"status": "stopped", "out": str(store.root)}


def elapsed(store: Store) -> float:
    launched = store.root / "private/launch.json"
    seconds = store.data.get("elapsed_s", 0)
    if launched.exists() and active(store):
        state = read_json(launched)
        seconds = max(seconds, state.get("elapsed_at_start", 0) + time.time() - state.get("started_at", time.time()))
    return seconds

