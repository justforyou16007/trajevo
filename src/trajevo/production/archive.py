"""`trajevo archive <run>`: shrink a run to what is worth keeping.

What a run writes while it produces serves three readers, and an ended assignment needs only two:

- **kept as it is**: the export, the frozen tasks, environments and base contexts, submissions,
  evaluations and the ledger, the solver and judge recordings (export reads them again and checks
  their hashes), threads and events.
- **kept smaller**: producer sessions' model recordings, rewritten as incremental records
  (`data/compact.py`; every request reads back the same), and their CLI event streams, gzipped
  (the progress page reads them as they are).
- **removed**: what only served to resume or run sessions and evaluations: session homes, ended
  sessions' environments, `trajevo check` scratch, finished job records, the empty task the tool
  listing used.

A run that has ended is archived whole; a run still producing, assignment by assignment as they
end (a later archive takes the ones that ended since). A run continued after it was archived whole
starts its sessions anew."""
from __future__ import annotations

from collections import OrderedDict
import gzip
import json
import os
from pathlib import Path
import shutil
import time

from trajevo.core.config import ConfigError
from trajevo.core.process import live_processes
from trajevo.core.state import Store

ENDED = ("completed", "stopped", "incomplete", "interrupted", "budget_exhausted")
ASSIGNMENT_ENDED = ("accepted", "unfinished", "cancelled")
REMOVED = ("homes", "checks", "empty-task")
KEPT_BASES = 32  # whole requests kept while rewriting, to rebuild the ones stored against them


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


def _compact_records(path: Path) -> bool:
    """Rewrite a recording as incremental records, in place, a line at a time (a producer's runs to
    hundreds of megabytes), keeping every request. A recording with a torn line or a request whose
    base is lost stays as it is, its gaps visible. Returns whether it was rewritten."""
    from trajevo.data.compact import Recent
    recent, whole, complete = Recent(), OrderedDict(), True
    temporary = path.with_name(path.name + ".tmp")
    with path.open(encoding="utf-8", errors="replace") as lines, temporary.open("w", encoding="utf-8") as out:
        for line in lines:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                complete = False
                break
            request, delta = entry.get("request"), entry.pop("delta", None)
            if isinstance(delta, dict) and isinstance(request, dict):
                base = whole.get(delta.get("base"))
                if base is None:
                    complete = False
                    break
                rebuilt = {key: base[key] for key in delta.get("same", []) if key in base}
                for key, value in request.items():
                    count = (delta.get("prefix") or {}).get(key)
                    rebuilt[key] = base[key][:count] + value if count else value
                request = rebuilt
            if isinstance(request, dict) and isinstance(entry.get("seq"), int):
                whole[entry["seq"]] = request
                while len(whole) > KEPT_BASES:
                    whole.popitem(last=False)
            stored, delta = recent.compact(path.stem, entry.get("seq", 0), request)
            out.write(json.dumps({**entry, "request": stored, **({"delta": delta} if delta else {})}, ensure_ascii=False) + "\n")
    if not complete:
        temporary.unlink()
        return False
    temporary.replace(path)
    return True


def _gzip_events(directory: Path) -> None:
    for path in sorted(directory.glob("turn-*")):
        if path.suffix in (".jsonl", ".err"):
            with path.open("rb") as source, gzip.open(path.with_name(path.name + ".gz"), "wb") as target:
                shutil.copyfileobj(source, target)
            path.unlink()


def shrink(root: Path, assignment: str) -> None:
    """What an ended assignment leaves behind, smaller: its home and its session's environment
    (gateway tokens, kept in access.json too) removed, its recording rewritten incrementally, its
    session events gzipped."""
    private = root / "private"
    _remove(private / "homes" / assignment)
    (private / f"{assignment}-env.json").unlink(missing_ok=True)
    record = private / "records" / f"{assignment}-producer.jsonl"
    if record.is_file():
        _compact_records(record)
    _gzip_events(private / "sessions" / assignment)


def archive(store: Store, active: bool) -> dict:
    """Shrink every ended assignment's traffic, and when the run has ended (and nothing of it is
    evaluated), the rest of what only served running it."""
    private = store.root / "private"
    ended = store.data.get("status") in ENDED and not active
    if ended and live_processes(private / "jobs"):
        raise ConfigError("an evaluation of this run is still running; archive the run when it has finished")
    before = _size(private)
    done = [name for name, item in store.data.get("assignments", {}).items() if ended or item.get("status") in ASSIGNMENT_ENDED]
    for name in done:
        shrink(store.root, name)
    if ended:
        for name in REMOVED:
            _remove(private / name)
        for record in (private / "jobs").glob("*.json") if (private / "jobs").is_dir() else []:
            record.unlink()
        for path in sorted((private / "records").glob("*-producer.jsonl")):
            _compact_records(path)
        for directory in sorted((private / "sessions").glob("*")):
            _gzip_events(directory)
        store.update(archived_at=time.time())
    return {"run": store.root.name, "whole_run": ended, "assignments": len(done),
            "private_mb_before": round(before / 2**20), "private_mb_after": round(_size(private) / 2**20)}
