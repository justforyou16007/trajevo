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
        stored, delta, best_score = request, None, (0, -1)
        for base_seq, base_req in recent:
            candidate_stored, parts = difference(request, base_req)
            score = (sum(parts["prefix"].values()) + len(parts["same"]), base_seq)
            if score[0] > 0 and score > best_score:
                best_score = score
                stored = candidate_stored
                delta = {"base": base_seq, **parts}
        self._recent[log] = [*recent, (seq, request)][-self.window:]
        while len(self._recent) > self.logs:
            self._recent.popitem(last=False)
        return stored, delta


def expand(entries: list[dict]) -> None:
    """Rebuild, in place, the requests of one log's entries stored as differences. An entry whose
    base is missing or whose delta is malformed (a line lost/corrupted in a crash) is marked
    `missing_request_base`."""
    full: dict[int, dict] = {}
    for entry in entries:
        delta, request = entry.get("delta"), entry.get("request")
        if isinstance(delta, dict) and isinstance(request, dict):
            base = full.get(delta.get("base"))
            same_keys = delta.get("same", [])
            prefix = delta.get("prefix") or {}
            if base is None or not isinstance(same_keys, list) or not isinstance(prefix, dict):
                entry["missing_request_base"] = True
                continue
            bad = False
            rebuilt = {}
            for key in same_keys:
                if not isinstance(key, str) or key not in base:
                    bad = True
                    break
                rebuilt[key] = base[key]
            if not bad:
                for key, value in request.items():
                    count = prefix.get(key)
                    if count:
                        if (isinstance(count, bool) or not isinstance(count, int) or count < 0
                                or not isinstance(base.get(key), list) or not isinstance(value, list)
                                or count > len(base[key])):
                            bad = True
                            break
                        rebuilt[key] = base[key][:count] + value
                    else:
                        rebuilt[key] = value
            if bad:
                entry["missing_request_base"] = True
                continue
            entry["request"] = request = rebuilt
            del entry["delta"]
        if isinstance(request, dict) and isinstance(entry.get("seq"), int):
            full[entry["seq"]] = request
