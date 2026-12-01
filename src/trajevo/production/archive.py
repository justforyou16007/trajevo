"""`trajevo archive <run>`: shrink a run to what is worth keeping.

- **kept as it is**: everything in `evidence/` (export reads the trial recordings again and checks
  their hashes), the export, what assignments read (`references/`, `shared/`, `work/`) and the logs
  but for what follows.
- **kept smaller**: producer sessions' CLI event streams (`logs/sessions/`), gzipped; the progress
  page reads them as they are. Their model recordings are already stored incrementally.
- **removed**: what only served to run sessions and evaluations: session homes and environments
  (gateway tokens, kept in access.json too), and once the run has ended, `trajevo check` output,
  finished job records and the empty task the tool listing used.

A run that has ended is archived whole; a run still producing, assignment by assignment as they
end (a later archive takes the ones that ended since). A run continued after it was archived whole
starts its sessions anew."""
from __future__ import annotations

import gzip
import os
from pathlib import Path
import shutil
import time

from trajevo.core.config import ConfigError
from trajevo.core.process import live_processes
from trajevo.core.state import Layout, Store

ENDED = ("completed", "stopped", "incomplete", "interrupted", "budget_exhausted")
ASSIGNMENT_ENDED = ("accepted", "unfinished", "cancelled")


def _long(path: Path) -> str:
    """A path Windows can reach past 260 characters (session homes nest deep)."""
    return "\\\\?\\" + str(path.resolve()) if os.name == "nt" else str(path)


def _size(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(_long(path)):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _remove(path: Path) -> None:
    if path.is_dir() or os.path.isdir(_long(path)):
        shutil.rmtree(_long(path), ignore_errors=True)


def _gzip_events(directory: Path) -> None:
    for path in sorted(directory.glob("turn-*")):
        if path.suffix in (".jsonl", ".err"):
            with path.open("rb") as source, gzip.open(path.with_name(path.name + ".gz"), "wb") as target:
                shutil.copyfileobj(source, target)
            path.unlink()


def shrink(root: Path, assignment: str) -> None:
    """What an ended assignment leaves behind, smaller: its home and its session's environment
    removed, its session events gzipped."""
    layout = Layout(root)
    _remove(layout.homes / assignment)
    (layout.env / f"{assignment}.json").unlink(missing_ok=True)
    _gzip_events(layout.sessions / assignment)


def archive(store: Store, active: bool) -> dict:
    """Shrink every ended assignment's traffic, and when the run has ended (and nothing of it is
    evaluated), the rest of what only served running it."""
    layout = store.layout
    ended = store.data.get("status") in ENDED and not active
    if ended and live_processes(layout.jobs):
        raise ConfigError("an evaluation of this run is still running; archive the run when it has finished")
    before = _size(layout.private) + _size(layout.logs)
    assignments = store.data.get("assignments", {})
    # A reused live session keeps running under the original host assignment's home/env/sessions
    # even after that first assignment was accepted; do not shrink a host while any follow-up is live.
    active_hosts = set() if ended else {
        item.get("session_host") or name
        for name, item in assignments.items()
        if item.get("status") not in ASSIGNMENT_ENDED
    }
    done = [
        name for name, item in assignments.items()
        if (ended or item.get("status") in ASSIGNMENT_ENDED) and name not in active_hosts
    ]
    for name in done:
        shrink(store.root, name)
    if ended:
        for folder in (layout.homes, layout.checks, layout.empty_task):
            _remove(folder)
        for record in layout.jobs.glob("*.json") if layout.jobs.is_dir() else []:
            record.unlink()
        for directory in sorted(layout.sessions.glob("*")):
            _gzip_events(directory)
        store.update(archived_at=time.time())
    return {"run": store.root.name, "whole_run": ended, "assignments": len(done),
            "private_and_logs_mb_before": round(before / 2**20),
            "private_and_logs_mb_after": round((_size(layout.private) + _size(layout.logs)) / 2**20)}
