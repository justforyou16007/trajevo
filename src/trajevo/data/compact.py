"""Incremental storage of recorded model requests. An agent sends its whole conversation with every
call, so a gateway log that kept each request whole grows with the square of the conversation:
one producer session of 363 calls took 128 MB. The gateway keeps each request as its difference
from an earlier one in the same log: the fields that are equal are named, and a message list that
starts like the earlier one keeps only its new messages. Nothing is lost; `expand` rebuilds every
request exactly, and readers go through it (`trajectory.load_entries`).

A stored record with a difference carries `"delta": {"base": <seq>, "same": [field, ...],
"prefix": {field: <count>}}`; its `request` holds the remaining fields, and a prefixed list only
the items after the first <count> of the base's."""
from __future__ import annotations

from collections import OrderedDict
import json
from typing import Any

LISTS = ("messages", "input")  # conversation lists: Anthropic and OpenAI chat messages, OpenAI Responses input
WINDOW = 4  # earlier requests of a log a new one may be stored against
LOGS = 64  # logs whose recent requests the gateway keeps in memory


def same(old: Any, new: Any) -> bool:
    """Equal as JSON: Python's `True == 1` and `1 == 1.0` must not let one value stand for another."""
    return old == new and json.dumps(old, sort_keys=True) == json.dumps(new, sort_keys=True)


def _prefix(base: list, items: list) -> int:
    count = 0
    for old, new in zip(base, items):
        if not same(old, new):
            break
        count += 1
    return count


def difference(request: dict, base: dict) -> tuple[dict, dict]:
    """`request` stored against `base`: the fields left to store, and the delta that restores it."""
    rest, equal, prefix = {}, [], {}
    for key, value in request.items():
        old = base.get(key)
        if key in base and same(old, value):
            equal.append(key)
        elif key in LISTS and isinstance(value, list) and isinstance(old, list) and (count := _prefix(old, value)):
            prefix[key] = count
            rest[key] = value[count:]
        else:
            rest[key] = value
    return rest, {"same": equal, "prefix": prefix}


def saved(request: dict, base: dict) -> int:
    """How many conversation items and fields storing against `base` leaves out."""
    _, delta = difference(request, base)
    return sum(delta["prefix"].values()) + len(delta["same"])


class Recent:
    """The last requests of each log, kept by the gateway to store new ones against."""

    def __init__(self, window: int = WINDOW, logs: int = LOGS):
        self.window, self.logs = window, logs
        self._recent: OrderedDict[str, list[tuple[int, dict]]] = OrderedDict()

    def forget(self, log: str) -> None:
        """Drop what is kept of a log that was moved away: its next request starts a new one."""
        self._recent.pop(log, None)

    def compact(self, log: str, seq: int, request: Any) -> tuple[Any, dict | None]:
        """The request to store for record `seq` of `log`, and its delta (None when stored whole)."""
        if not isinstance(request, dict):
            return request, None
        recent = self._recent.pop(log, [])
        best = max(recent, key=lambda item: (saved(request, item[1]), item[0]), default=None)
        stored, delta = request, None
        if best is not None and saved(request, best[1]):
            stored, parts = difference(request, best[1])
            delta = {"base": best[0], **parts}
        self._recent[log] = [*recent, (seq, request)][-self.window:]
        while len(self._recent) > self.logs:
            self._recent.popitem(last=False)
        return stored, delta


def expand(entries: list[dict]) -> None:
    """Rebuild, in place, the requests of one log's entries stored as differences. An entry whose
    base is missing (a line lost to a crash) is marked `missing_request_base`."""
    full: dict[int, dict] = {}
    for entry in entries:
        delta, request = entry.get("delta"), entry.get("request")
        if isinstance(delta, dict) and isinstance(request, dict):
            base = full.get(delta.get("base"))
            if base is None:
                entry["missing_request_base"] = True
                continue
            rebuilt = {key: base[key] for key in delta.get("same", []) if key in base}
            for key, value in request.items():
                count = (delta.get("prefix") or {}).get(key)
                rebuilt[key] = base[key][:count] + value if count else value
            entry["request"] = request = rebuilt
            del entry["delta"]
        if isinstance(request, dict) and isinstance(entry.get("seq"), int):
            full[entry["seq"]] = request
