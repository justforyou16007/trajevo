"""Model call usage accounting across producer sessions and evaluation trials.

Each recording is read line by line (never loaded whole into memory) and cached by
`(size, mtime_ns)` in `logs/.usage-files.json` so periodic exports only rescan files that grew."""
from __future__ import annotations

import json
from pathlib import Path

from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store


def _empty_usage_row() -> dict:
    return {"calls": 0, "errors": 0, "latency_s": 0, "calls_without_usage": 0, "usage": {}}


def _count(roles: dict[str, dict], entry: dict) -> None:
    role = entry.get("endpoint", "unknown")
    row = roles.setdefault(role, _empty_usage_row())
    row["calls"] += 1
    # Claude Code asks for a token count the upstream may not offer; its 404 is no failure.
    if not str(entry.get("path", "")).endswith("count_tokens"):
        row["errors"] += int(bool(entry.get("error")) or (entry.get("status") or 0) >= 400)
    row["latency_s"] += entry.get("latency_s", 0)
    usage = (entry.get("response") or {}).get("usage") or {}
    row["calls_without_usage"] += int(not usage)

    def add(values, prefix=""):
        for name, value in values.items():
            key = prefix + name
            if isinstance(value, dict):
                add(value, key + ".")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                row["usage"][key] = row["usage"].get(key, 0) + value
    add(usage)


def _file_usage(path: Path) -> dict[str, dict]:
    """Usage counts of one recording, read a line at a time: they need no request, and a producer's
    recording runs to hundreds of megabytes."""
    roles: dict[str, dict] = {}
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line torn by an interrupted append
            if not isinstance(entry, dict):
                continue
            entry.pop("request", None)
            _count(roles, entry)
    return roles


def usage_report(store: Store) -> dict:
    """Model calls, errors, latency and usage per role, of producer sessions and trials alike. Each
    recording is counted once until it grows (`logs/.usage-files.json` keeps the counts by file),
    not read again every export."""
    cache_path = store.layout.logs / ".usage-files.json"
    try:
        cache = read_json(cache_path) if cache_path.is_file() else {}
    except (OSError, ValueError):
        cache = {}
    files, roles = {}, {}
    recordings = [path for folder in (store.layout.session_calls, store.layout.trial_calls) for path in sorted(folder.glob("*.jsonl"))]
    for path in recordings:
        name = f"{path.parent.parent.name}/{path.name}"
        try:
            stamp = [path.stat().st_size, path.stat().st_mtime_ns]
            known = cache.get(name)
            files[name] = known if known and known["stamp"] == stamp else {"stamp": stamp, "roles": _file_usage(path)}
        except FileNotFoundError:
            continue  # a trial bought again renames its recording while this export reads it; its new name is counted next time
        for role, part in files[name]["roles"].items():
            row = roles.setdefault(role, _empty_usage_row())
            for field in ("calls", "errors", "latency_s", "calls_without_usage"):
                row[field] += part[field]
            for key, value in part["usage"].items():
                row["usage"][key] = row["usage"].get(key, 0) + value
    write_json(cache_path, files)
    result = {"roles": roles, "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
              "note": "Usage counters retain provider names; nested/cache counters may overlap. Pricing is not configured."}
    write_json(store.layout.usage, result)
    return result
