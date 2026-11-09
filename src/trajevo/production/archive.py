"""`trajevo archive <run>`: shrink a run that has ended to what is worth keeping.

What a run writes while it produces serves three readers, and an ended run needs only two:

- **kept as it is**: the export, the frozen tasks, environments and base contexts, submissions,
  evaluations and the ledger, the solver and judge recordings (export reads them again and checks
  their hashes), threads and events.
- **kept smaller**: producer sessions' model recordings, rewritten as incremental records
  (`data/compact.py`; every request reads back the same), and their CLI event streams, gzipped
  (the progress page reads them as they are).
- **removed**: what only served to resume or run sessions and evaluations: session homes, `trajevo
  check` scratch, finished job records, the empty task the tool listing used.

A run continued after archiving starts its sessions anew; archiving is for runs that are done."""
from __future__ import annotations

import gzip
import json
import time

from trajevo.core.config import ConfigError
from trajevo.core.fsutil import remove_tree
from trajevo.core.process import live_processes
from trajevo.core.state import Store

ENDED = ("completed", "stopped", "incomplete", "interrupted", "budget_exhausted")
REMOVED = ("homes", "checks", "empty-task")


def _size(path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() else 0


def _compact_records(path) -> None:
    """Rewrite a producer recording as incremental records, in place, keeping every request."""
    from trajevo.data.compact import Recent
    from trajevo.data.trajectory import _read_log
    entries, bad = _read_log(path)
    if bad or any(entry.get("missing_request_base") for entry in entries):
        return  # a torn line or a lost base: leave the recording as it is, its gaps visible
    recent, lines = Recent(), []
    for entry in entries:
        stored, delta = recent.compact(path.stem, entry.get("seq", 0), entry.get("request"))
        entry = {key: value for key, value in entry.items() if key not in ("delta", "missing_request_base")}
        lines.append(json.dumps({**entry, "request": stored, **({"delta": delta} if delta else {})}, ensure_ascii=False))
    temporary = path.with_suffix(".jsonl.tmp")
    temporary.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    temporary.replace(path)


def archive(store: Store, active: bool) -> dict:
    if active or store.data.get("status") not in ENDED:
        raise ConfigError(f"{store.root.name} is {store.data.get('status')}{' and active' if active else ''}; "
                          "archive a run once it has ended")
    private = store.root / "private"
    if live_processes(private / "jobs"):
        raise ConfigError("an evaluation of this run is still running; archive the run when it has finished")
    before = _size(private)
    for name in REMOVED:
        remove_tree(private / name)
    for record in (private / "jobs").glob("*.json") if (private / "jobs").is_dir() else []:
        record.unlink()
    for path in sorted((private / "records").glob("*-producer.jsonl")):
        _compact_records(path)
    for path in sorted((private / "sessions").glob("*/turn-*")):
        if path.suffix in (".jsonl", ".err"):
            path.with_name(path.name + ".gz").write_bytes(gzip.compress(path.read_bytes()))
            path.unlink()
    store.update(archived_at=time.time())
    after = _size(private)
    return {"run": store.root.name, "private_mb_before": round(before / 2**20), "private_mb_after": round(after / 2**20)}
