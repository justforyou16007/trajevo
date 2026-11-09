"""The run report a producing run sends its desk every `desk.review_minutes`: how each direction
fared in the last interval, where places are short, and how the machine and the model service
hold up. Milestone events tell the desk what happened; the report gives it what it needs to steer:
the load, the plan, which direction to guide or drop."""
from __future__ import annotations

from collections import Counter
import time

from trajevo.core.config import Config
from trajevo.core.fsutil import read_json
from trajevo.core.process import host_memory_gb
from trajevo.core.state import Store


def window(store: Store, since: float) -> tuple[Counter, Counter, dict[str, Counter]]:
    """Accepted and rejected submissions per direction finished since `since`, and the rejections'
    reasons."""
    from trajevo.production.wiki import reason_of
    accepted, rejected, reasons = Counter(), Counter(), {}
    work = store.assignments()
    for item in store.submissions().values():
        if item.get("finished_at", 0) < since:
            continue
        if (work.get(item.get("assignment") or "") or {}).get("kind") == "adopt":
            continue
        if item.get("status") == "accepted":
            accepted[item["direction"]] += 1
        elif item.get("status") == "rejected":
            rejected[item["direction"]] += 1
            reasons.setdefault(item["direction"], Counter())[reason_of(item)] += 1
    return accepted, rejected, reasons


def demand(store: Store, config: Config, most: int = 50) -> int:
    """Assignments that would start now if the load allowed, up to `most`: what more places would
    be used for."""
    from trajevo.production import assignments as planner
    free = max(0, store.load(config)["producers"] - planner.working(store))
    return max(0, len(planner.plan_next(store, config, free=free + most)) - free)


def model_errors(store: Store) -> dict[str, int]:
    path = store.root / "reports/usage.json"
    try:
        return {role: row.get("errors", 0) for role, row in read_json(path)["roles"].items()} if path.is_file() else {}
    except (OSError, ValueError, KeyError):
        return {}


def report(store: Store, config: Config, since: float, errors_before: dict[str, int]) -> str:
    from trajevo.core.slots import busy
    from trajevo.production import assignments as planner
    minutes = max(1, round((time.time() - since) / 60))
    members = planner.pool(store)
    made = {name: len(planner.made(store, items)) for name, items in members.items()}
    total, target = sum(made.values()), store.target()
    accepted, rejected, reasons = window(store, since)
    rate = sum(accepted.values()) * 60 / minutes
    lines = [f"Run report for `{store.root.name}`, the last {minutes} minutes: {total}/{target} accepted tasks, "
             f"{sum(accepted.values())} accepted and {sum(rejected.values())} rejected in the interval"
             + (f" (about {rate:.1f} an hour; at that pace about {(target - total) / rate:.0f} hours to the target)." if rate else ".")]
    live = Counter((item["direction"], item["kind"]) for item in store.assignments().values() if item["status"] in planner.LIVE)
    paused, saturated = store.data.get("paused") or {}, store.data.get("saturated") or {}
    for direction in store.directions():
        name = direction["id"]
        parts = [f"{made.get(name, 0)}/{direction['count']} (cap {planner.cap(direction, config)})",
                 f"+{accepted[name]} -{rejected[name]}"]
        if reasons.get(name):
            parts.append("rejected for " + ", ".join(f"{reason} ×{count}" for reason, count in reasons[name].most_common(2)))
        at_work = [f"{live[(name, kind)]} {kind}" for kind in ("build", "derive", "adopt") if live[(name, kind)]]
        parts.append("at work: " + (", ".join(at_work) or "none"))
        if name in saturated:
            parts.append(f"saturated: {saturated[name].get('reason', '')}")
        if name in paused:
            parts.append(f"PAUSED: {paused[name].get('reason', '')}")
        lines.append(f"- {name}: " + "; ".join(parts))
    load = store.load(config)
    try:
        wanting = demand(store, config)
    except Exception as exc:  # the report goes out without it
        wanting, lines = 0, [*lines, f"(places wanted could not be counted: {type(exc).__name__}: {exc})"]
    lines.append(f"Places: {planner.working(store)} sessions at work under a load of {load['producers']}; "
                 + (f"{'at least ' if wanting >= 50 else ''}{wanting} more assignments would start with more places, so "
                    "the load is what limits the pace." if wanting else "every assignment that can start has a place."))
    machine = []
    if memory := host_memory_gb():
        machine.append(f"host memory {memory[0]} GB free of {memory[1]} GB (a producer session takes about 0.1-0.3 GB)")
    slots = store.root / "private/slots"
    machine.append(f"trials {busy(slots, 'trial', load['trials'])}/{load['trials']}, Harbor jobs {busy(slots, 'harbor', load['harbor'])}/{load['harbor']}")
    unscored = sum(item.get("status") == "unscored" and item.get("finished_at", 0) >= since for item in store.submissions().values())
    errors = {role: count - errors_before.get(role, 0) for role, count in model_errors(store).items()
              if count > errors_before.get(role, 0)}
    if unscored:
        machine.append(f"{unscored} submissions unscored")
    if errors:
        machine.append("model call errors " + ", ".join(f"{role} {count}" for role, count in sorted(errors.items())))
    lines.append("Machine: " + "; ".join(machine) + ".")
    lines.append("Steer from this: raise the load (`trajevo load`) while places are short and the machine and the model "
                 "service keep up, lower it when memory runs short or calls fail; guide or drop a direction that does not "
                 "produce, give more share to one that does (`trajevo plan`), add a direction when the target is out of reach.")
    return "\n".join(lines)
