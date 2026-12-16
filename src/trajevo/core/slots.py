"""The queue every evaluation waits in, shared by all of a run's processes.

At most N of a kind run at once, whichever producer session started them. N is read again while
waiting, so `trajevo load` applies to what is already queued and not only to what joins later.

A place is not a position in a line. Evaluations leave in the order they finish, and a reference
run takes seconds where a solver attempt takes hours, so the queue is a set of places and a job
waits for any one of them.

Places are files, because evaluations run in processes of their own (`trajevo evaluate`, one per
submission) and a queue only one process could see would bound nothing. A place is held by a lock
on its file, so a job whose process dies releases it: the operating system does that, and nothing
has to notice the death to recover from it. Beside each lock a note says what holds it, for reports
and for an operator looking at a run that is not moving; a note left beside a free place is what a
finished job did not get to clean up and says nothing about now.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from filelock import FileLock, Timeout

from trajevo.core.fsutil import write_json

WAIT_S = 2
# Slots this process holds: POSIX file locks belong to a process, so it must not take one twice.
_HELD: set[str] = set()


def _lock_path(directory: Path, kind: str, index: int) -> str:
    return str(directory / f"{kind}-{index}.lock")


def _note_path(directory: Path, kind: str, index: int) -> Path:
    return directory / f"{kind}-{index}.json"


@asynccontextmanager
async def slot(directory: Path, kind: str, limit: Callable[[], int],
               what: str | None = None, label: str | None = None) -> AsyncGenerator[int]:
    """Hold one of `limit()` slots named `kind` until the block ends; waits while all are taken.
    `what` and `label` are written beside the slot so a report can say what is running."""
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(max(1, limit())):
            path = _lock_path(directory, kind, index)
            if path in _HELD:
                continue
            lock = FileLock(path, timeout=0)
            try:
                lock.acquire()
            except Timeout:
                continue
            _HELD.add(path)
            note = _note_path(directory, kind, index)
            try:
                if what:
                    try:
                        write_json(note, {"job": what, "label": label, "pid": os.getpid(),
                                          "since": time.time()})
                    except OSError:
                        pass
                yield index
            finally:
                _HELD.discard(path)
                try:
                    note.unlink(missing_ok=True)
                except OSError:
                    pass
                lock.release()
            return
        await asyncio.sleep(WAIT_S)


def _taken(directory: Path, kind: str, index: int) -> bool:
    path = _lock_path(directory, kind, index)
    if path in _HELD:
        return True
    lock = FileLock(path, timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return True
    lock.release()
    return False


def busy(directory: Path, kind: str, limit: int) -> int:
    """How many of the first `limit` slots are held now, by any process."""
    if not directory.is_dir():
        return 0
    return sum(_taken(directory, kind, index) for index in range(limit))


def queued(directory: Path, kind: str, limit: int) -> dict:
    """The queue as a report shows it: how full it is, and what is in it by label."""
    running = []
    if directory.is_dir():
        for index in range(limit):
            if not _taken(directory, kind, index):
                continue
            note = _note_path(directory, kind, index)
            try:
                running.append(json.loads(note.read_text(encoding="utf-8")) if note.is_file() else {})
            except (OSError, ValueError):
                running.append({})
    labels: dict[str, int] = {}
    for item in running:
        labels[item.get("label") or "unknown"] = labels.get(item.get("label") or "unknown", 0) + 1
    return {"running": len(running), "limit": limit, "labels": labels,
            "jobs": sorted(item["job"] for item in running if item.get("job"))}
