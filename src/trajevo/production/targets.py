"""Soft scenario expectations and fair selection under the global SFT limit."""
from collections import deque
from typing import Any


def scenario_targets(ids: list[str], total: int | None,
                     expected: dict[str, int | None] | None = None) -> dict[str, int | None]:
    if total is None or not ids:
        return dict.fromkeys(ids)
    expected = expected or {}
    fixed = {name: expected[name] for name in ids if expected.get(name) is not None}
    missing = [name for name in ids if name not in fixed]
    remainder = max(0, total - sum(fixed.values()))
    base, extra = divmod(remainder, len(missing)) if missing else (0, 0)
    weights = {**fixed, **{name: base + (i < extra) for i, name in enumerate(missing)}}
    weight_sum = sum(weights.values())
    if not weight_sum:
        weights, weight_sum = dict.fromkeys(ids, 1), len(ids)
    # Normalize approximate agent counts to the requested global total.
    counts = {name: total * weights[name] // weight_sum for name in ids}
    order = sorted(ids, key=lambda name: -(total * weights[name] % weight_sum))
    for name in order[:total - sum(counts.values())]:
        counts[name] += 1
    return counts


def balanced_sft(records: list[dict[str, Any]], limit: int | None,
                 expectations: dict[str, int | None] | None = None) -> list[dict[str, Any]]:
    if limit is None:
        return records
    groups: dict[str, deque] = {}
    for record in records:
        groups.setdefault(record['meta']['scenario'], deque()).append(record)
    targets = scenario_targets(list(groups), limit) if expectations is None else expectations
    selected = []
    counts = {name: min(len(group), targets.get(name) or 0) for name, group in groups.items()}
    active = deque(name for name in groups if counts[name])
    while active and len(selected) < limit:
        name = active.popleft()
        selected.append(groups[name].popleft())
        counts[name] -= 1
        if counts[name]:
            active.append(name)
    active = deque(group for group in groups.values() if group)
    while active and len(selected) < limit:
        group = active.popleft()
        selected.append(group.popleft())
        if group:
            active.append(group)
    return selected
