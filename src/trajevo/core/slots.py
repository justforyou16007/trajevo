"""Slots shared by every process of a run: at most N evaluations of a kind run at once, whichever
producer session started them. N is read again while waiting, so `trajevo load` applies at once."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from filelock import FileLock, Timeout

WAIT_S = 2
# Slots this process holds: POSIX file locks belong to a process, so it must not take one twice.
_HELD: set[str] = set()


@asynccontextmanager
async def slot(directory: Path, kind: str, limit: Callable[[], int]) -> AsyncGenerator[int]:
    """Hold one of `limit()` slots named `kind` until the block ends; waits while all are taken."""
    directory.mkdir(parents=True, exist_ok=True)
    while True:
        for index in range(max(1, limit())):
            path = str(directory / f"{kind}-{index}.lock")
            if path in _HELD:
                continue
            lock = FileLock(path, timeout=0)
            try:
                lock.acquire()
            except Timeout:
                continue
            _HELD.add(path)
            try:
                yield index
            finally:
                _HELD.discard(path)
                lock.release()
            return
        await asyncio.sleep(WAIT_S)


def busy(directory: Path, kind: str, limit: int) -> int:
    """How many of the first `limit` slots are held now, by any process."""
    if not directory.is_dir():
        return 0
    held = 0
    for index in range(limit):
        path = str(directory / f"{kind}-{index}.lock")
        if path in _HELD:
            held += 1
            continue
        lock = FileLock(path, timeout=0)
        try:
            lock.acquire()
            lock.release()
        except Timeout:
            held += 1
    return held
