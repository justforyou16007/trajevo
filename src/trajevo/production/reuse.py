"""Library tasks a direction tries again as they are (`reuse` in its direction): no producer session
writes or changes them. The supervisor hands each in under its direction, as the desk would, and it
is evaluated like any other task: the copy checks, the review, the reference and doing nothing, then
the run's model tries it. An accepted one counts among the direction's tasks and is exported, and
derive assignments may take it as a parent; one the review rejects, or whose reference no longer
passes, shows the library item no longer holds up under this TrajEvo.

A reused task keeps its library name (with the tail of its library key when two in a direction
share one), runs on the environment it was accepted on, and is never compared with its own library
copy. What became of each is kept in run.json (`reuse`): the revision it was handed in as, or why it
was refused before anything was bought. A reused task stays with the direction it was first handed
in under, whatever later plans say.

Handing one in (copying, freezing and checking it, listing its environment's tools) runs in a process
of its own (`trajevo hand-in-reused`), so the supervisor's round never waits for it: the task is
`handing` until the process leaves its result under private/reuse/ and ends."""
from __future__ import annotations

from collections import Counter
import hashlib
from pathlib import Path
import time

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json, remove_tree, write_json
from trajevo.core.state import Store
from trajevo.production.library import Library, project_of

FINAL = ("accepted", "rejected")
RETRY_S = 600  # after an evaluation ended without a verdict, the wait before the next, doubling up to an hour


def expand(library: Library, entries: list[str]) -> list[str]:
    """The library tasks a direction's `reuse` names: `task:<name>` itself, `world:<name>` every
    ready task the world lists. Each must be usable."""
    found: list[str] = []
    for ident in entries:
        item = library.usable(ident)
        if item["kind"] == "world":
            for task in item.get("tasks") or []:
                try:
                    library.usable(task)
                except ConfigError:
                    continue  # retired or incomplete: the world's other tasks still go
                found.append(task)
        elif item["kind"] == "task":
            found.append(ident)
        else:
            raise ConfigError(f"{ident}: reuse names library tasks or worlds")
    return list(dict.fromkeys(found))


def state(store: Store) -> dict[str, dict]:
    return store.data.setdefault("reuse", {})


def named(store: Store, direction: str | None = None) -> list[tuple[str, str]]:
    """(direction, library task) for every task the plan reuses."""
    return [(item["id"], ident) for item in store.directions() if direction in (None, item["id"])
            for ident in item.get("reuse") or []]


def outcome(store: Store, ident: str) -> str:
    """What became of a reused task: waiting (not handed in yet), refused (before anything was
    bought), evaluating (or waiting to be evaluated again), accepted or rejected."""
    entry = state(store).get(ident)
    if entry is None:
        return "waiting"
    if entry.get("status") == "refused":
        return "refused"
    if entry.get("status") == "handing":
        return "evaluating"
    status = (store.submission(entry["key"]) or {}).get("status")
    return str(status) if status in FINAL else "evaluating"


def progress(store: Store, direction: str) -> dict:
    """How a direction's reused tasks have fared, and the commonest reasons for rejection."""
    from trajevo.production.wiki import reason_of
    counts: Counter = Counter()
    reasons: Counter = Counter()
    for _, ident in named(store, direction):
        found = outcome(store, ident)
        counts[found] += 1
        if found == "rejected":
            reasons[reason_of(store.submission(state(store)[ident]["key"]) or {})] += 1
    return {"named": sum(counts.values()), "accepted": counts["accepted"], "rejected": counts["rejected"],
            "refused": counts["refused"], "waiting": counts["waiting"] + counts["evaluating"],
            "reasons": ", ".join(f"{reason} ×{count}" for reason, count in reasons.most_common(2))}


def pending(store: Store, direction: str) -> int:
    """Reused tasks of a direction not judged yet: they hold places in its share."""
    return sum(outcome(store, ident) in ("waiting", "evaluating") for _, ident in named(store, direction))


def name_of(store: Store, direction: str, ident: str, item: dict) -> str:
    """The task's name in this run: the library task's own, unless a task of the direction (made
    here, or reused) has it already; a reused task never becomes another task's revision."""
    taken = {entry.get("name") for other, entry in state(store).items() if other != ident and entry["direction"] == direction}
    names = store.layout.private / "names" / direction
    name = item["task"]
    return name if name not in taken and not (names / f"{name}.json").exists() else f"{name}-{ident.rsplit('-', 1)[-1][:8]}"


def evaluator_alive(store: Store, key: str) -> bool:
    from trajevo.production.submit import evaluator, job_alive
    return job_alive(evaluator(store, key))


def _slug(ident: str) -> str:
    return hashlib.sha256(ident.encode()).hexdigest()[:16]


def job_record(store: Store, ident: str) -> Path:
    return store.layout.jobs / f"reuse-{_slug(ident)}.pid.json"


def result_path(store: Store, ident: str) -> Path:
    return store.layout.private / "reuse" / f"{_slug(ident)}.json"


def hand_in_alive(store: Store, ident: str) -> bool:
    from trajevo.production.submit import job_alive
    return job_alive(job_record(store, ident))


def due(store: Store, now: float | None = None) -> tuple[list[tuple[str, str]], list[str], int]:
    """What the supervisor should do this round: reused tasks to hand in, revisions whose evaluation
    stopped without a verdict (a service failed, or its process died) to evaluate again once their
    wait is over, and how many are being evaluated now. Unscored is never the task's fault, so it is
    tried again for as long as the run goes on, ever less often."""
    now = time.time() if now is None else now
    fresh, again, busy = [], [], 0
    for direction, ident in named(store):
        entry = state(store).get(ident)
        if entry is None:
            fresh.append((direction, ident))
            continue
        if entry.get("status") == "refused":
            continue
        if entry.get("status") == "handing":
            busy += 1  # its evaluation follows the hand-in
            continue
        item = store.submission(entry["key"]) or {}
        if item.get("status") in FINAL:
            continue
        if evaluator_alive(store, entry["key"]):
            busy += 1
        elif now >= entry.get("retry_at", 0):
            again.append(entry["key"])
    return fresh, again, busy


def start(store: Store, direction: str, ident: str, config_path: Path, project: Path) -> None:
    """Hand a reused task in, in a process of its own; it is `handing` until `merge` brings in what
    the process came to. Its name in the run is chosen here, so two hand-ins never share one."""
    from trajevo.production.submit import detached
    if hand_in_alive(store, ident) or result_path(store, ident).is_file():
        # A process of an earlier supervisor at work on it, or done: merged, never started twice.
        state(store)[ident] = {"direction": direction, "name": "", "status": "handing"}
        store.save()
        return
    try:
        name = name_of(store, direction, ident, Library(project_of(store)).usable(ident))
    except ConfigError as exc:
        state(store)[ident] = {"direction": direction, "status": "refused", "reason": str(exc)[:500]}
        raise
    state(store)[ident] = {"direction": direction, "name": name, "status": "handing"}
    store.save()  # claimed before the process starts: a supervisor stopped meanwhile merges its result
    try:
        detached(store, job_record(store, ident), ["hand-in-reused", store.root.name, direction, ident, name],
                 store.layout.job_logs / f"reuse-{_slug(ident)}.log", config_path, project)
    except (RuntimeError, OSError):
        del state(store)[ident]  # handed in again next round
        store.save()
        raise


async def run_job(store: Store, config: Config, direction: str, ident: str, name: str,
                  config_path: Path, project: Path) -> dict:
    """The process `start` started: hand the task in, leave the result for the supervisor, and
    start its evaluation. The run's state is the supervisor's: this process only reads it."""
    from trajevo.production.submit import spawn
    try:
        key = await hand_in(store, config, direction, ident, name)
    except ConfigError:
        write_json(result_path(store, ident), state(store)[ident])
        return state(store)[ident]
    # The machine failing raises on: no result is left, and the task is handed in again.
    write_json(result_path(store, ident), state(store)[ident])
    spawn(store, key, config_path, project)
    return state(store)[ident]


def merge(store: Store) -> list[str]:
    """Bring in what hand-ins in processes of their own came to, once each has ended; one that
    ended without a result (the machine failed) is handed in again. Returns what to log."""
    lines = []
    for ident, entry in list(state(store).items()):
        if entry.get("status") != "handing" or hand_in_alive(store, ident):
            continue
        path = result_path(store, ident)
        if not path.is_file():
            del state(store)[ident]
            lines.append(f"Reused {ident} could not be handed in (the machine failed); it is handed in again.")
            continue
        state(store)[ident] = found = read_json(path)
        lines.append(f"Reused {ident} was refused: {found.get('reason')}" if found.get("status") == "refused"
                     else f"Reused {ident} handed in as {found.get('key')}")
    return lines


async def hand_in(store: Store, config: Config, direction: str, ident: str, name: str | None = None) -> str:
    """Copy a library task under its name in this run (`name`, or one chosen here) and hand it in;
    returns its revision. A task that cannot be handed in (its environment no longer loads, its
    tools changed) is refused, with why, and never tried again."""
    from trajevo.agents.deployment import DockerUnavailable
    from trajevo.production.submit import Submission
    library = Library(project_of(store))
    try:
        item = library.usable(ident)
        name = name or name_of(store, direction, ident, item)
        work = store.layout.work / ".reuse" / direction / name  # no direction id starts with a dot
        if work.exists():
            remove_tree(work)
        copy_tree(library.path(ident) / "task", work)
        environment = (library.root / "environments" / (item.get("environment") or "")[:16]) if item["track"] == "harness" else None
        key, _, _ = await Submission(store, config).hand_in(direction, work, environment, reused=ident)
    except DockerUnavailable as exc:  # the machine failed, not the task: handed in again next round
        raise RuntimeError(str(exc)) from exc
    except ConfigError as exc:
        state(store)[ident] = {"direction": direction, "status": "refused", "reason": str(exc)[:500]}
        raise
    state(store)[ident] = {"direction": direction, "name": name, "key": key, "status": "handed"}
    return key


def unscored(store: Store, key: str, now: float | None = None) -> None:
    """Count an evaluation of a reused task started again after one ended without a verdict, and
    when the next may start if this one ends so too."""
    now = time.time() if now is None else now
    for entry in state(store).values():
        if entry.get("key") == key:
            entry["unscored"] = entry.get("unscored", 0) + 1
            entry["retry_at"] = now + min(RETRY_S * 2 ** (entry["unscored"] - 1), 3600)
