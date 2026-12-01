"""The evaluation ledger: every verdict the host writes is appended to `evidence/ledger.jsonl` as a
link of a hash chain, holding the digest of the file it wrote (its path relative to `evidence/`).
Every use of a kept verdict checks that file against the chain (`ensure`), and a final export (the
end of the run, `trajevo export`) checks every file, so a verdict edited afterwards, by a person or
by an agent on this machine, is not exported. Counting progress (status, the progress page, the
periodic export, the sibling check) checks the chain only: rehashing thousands of verdicts each
time cost minutes in a fresh process.

This notices changes; it cannot stop someone who rewrites the whole chain."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

from filelock import FileLock

from trajevo.core.config import ConfigError
from trajevo.core.fsutil import append_jsonl, file_digest, read_jsonl
from trajevo.core.state import Store

GENESIS = "0" * 64


def _hash(entry: dict) -> str:
    body = {key: value for key, value in entry.items() if key != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def record(store: Store, key: str, stage: str, path: Path) -> None:
    """Append the digest of a verdict file the host just wrote."""
    ledger = store.layout.ledger
    with FileLock(str(store.layout.lock("ledger")), timeout=60):
        rows = read_jsonl(ledger)
        previous = rows[-1]["hash"] if rows else GENESIS
        entry = {"seq": len(rows) + 1, "ts": time.time(), "key": key, "stage": stage,
                 "file": path.relative_to(store.layout.evidence).as_posix(), "sha256": file_digest(path), "prev": previous}
        entry["hash"] = _hash(entry)
        append_jsonl(ledger, [entry])


_VERIFIED: dict[str, tuple[tuple[int, int], dict[str, str], list[str]]] = {}


def verify(store: Store) -> tuple[dict[str, str], list[str]]:
    """The recorded digest of every verdict file whose chain is intact, and what is wrong. The chain
    is checked again whenever the ledger's size or modification time changes."""
    path = store.layout.ledger
    try:
        stat = path.stat()
        stamp = (stat.st_size, stat.st_mtime_ns)
    except FileNotFoundError:
        stamp = (0, 0)
    known = _VERIFIED.get(str(path))
    if known and known[0] == stamp:
        return dict(known[1]), list(known[2])
    latest, problems = _verify(path)
    _VERIFIED[str(path)] = (stamp, latest, problems)
    return dict(latest), list(problems)


def _verify(path: Path) -> tuple[dict[str, str], list[str]]:
    problems: list[str] = []
    latest: dict[str, str] = {}
    previous = GENESIS
    if not path.is_file():
        return latest, problems
    for line_no, raw in enumerate(path.read_text(encoding="utf-8-sig", errors="replace").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            problems.append(f"the ledger is broken at line {line_no} (unparseable JSON); verdicts after it are not trusted")
            break
        if not isinstance(row, dict) or row.get("prev") != previous or row.get("hash") != _hash(row) or not isinstance(row.get("file"), str):
            problems.append(f"the ledger is broken at entry {row.get('seq') if isinstance(row, dict) else line_no}; verdicts after it are not trusted")
            break
        latest[row["file"]] = row["sha256"]
        previous = row["hash"]
    return latest, problems


def trusted(store: Store, files: bool = False) -> tuple[set[str], list[str]]:
    """Verdict files (paths relative to `evidence/`) the ledger holds, and every mismatch found. With
    `files`, each file is also hashed and must match its record; a long-lived process hashes a file
    again only when its size or modification time changes."""
    if not files:
        latest, problems = verify(store)
        return set(latest), problems
    latest, problems = _verify(store.layout.ledger)  # the full check trusts no cache
    good = set()
    for relative, digest in latest.items():
        path = store.layout.evidence / relative
        try:
            if not path.is_file():
                raise FileNotFoundError(path)
            current = file_digest(path)
        except FileNotFoundError:
            problems.append(f"{relative} is recorded but missing")
            continue
        if current != digest:
            problems.append(f"{relative} was changed after the host wrote it")
        else:
            good.add(relative)
    return good, problems


def ensure(store: Store, key: str, stage: str, path: Path) -> None:
    """Before a kept verdict is used again: one a crash left unrecorded is recorded now, one changed
    since the host recorded it is refused."""
    latest, problems = verify(store)
    if problems:
        raise ConfigError(problems[0])
    relative = path.relative_to(store.layout.evidence).as_posix()
    if relative not in latest:
        record(store, key, stage, path)
    elif latest[relative] != file_digest(path):
        raise ConfigError(f"{relative} was changed after the host wrote it; that evidence is not used")


def accepted(store: Store, good: set[str] | None = None) -> dict[tuple[str, str], tuple[str, dict]]:
    """The accepted revision that counts for each task (direction, name): its latest whose verdict
    the ledger holds (`good`: those checked against their files). Progress, status and export all
    count by this."""
    if good is None:
        good, _ = trusted(store)
    found = {}
    for key, item in store.submissions().items():
        if item.get("status") == "accepted" and f"submissions/{key}.json" in good:
            found[(item["direction"], item["task"])] = (key, item)
    return found
