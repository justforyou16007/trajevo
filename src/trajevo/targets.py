"""Soft scenario expectations and fair selection under the global SFT limit."""
from collections import deque
from typing import Any


def scenario_targets(ids: list[str], total: int | None) -> dict[str, int | None]:
    if total is None or not ids:
        return dict.fromkeys(ids)
    base, extra = divmod(total, len(ids))
    return {name: base + (i < extra) for i, name in enumerate(ids)}


def balanced_sft(records: list[dict[str, Any]], limit: int | None) -> list[dict[str, Any]]:
    if limit is None:
        return records
    groups: dict[str, deque] = {}
    for record in records:
        groups.setdefault(record['meta']['scenario'], deque()).append(record)
    active = deque(groups.values())
    selected = []
    while active and len(selected) < limit:
        group = active.popleft()
        selected.append(group.popleft())
        if group:
            active.append(group)
    return selected
