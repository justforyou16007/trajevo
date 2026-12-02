"""The run report a producing run sends its desk every `desk.review_minutes`: how each direction
fared in the last interval, where places are short, and how the machine and the model service
hold up. Milestone events tell the desk what happened; the report gives it what it needs to steer:
the load, the plan, which direction to guide or drop."""
from __future__ import annotations

from collections import Counter
import time

from trajevo.core.config import Config
from trajevo.core.fsutil import read_json
from trajevo.core.process import host_commit_gb, host_memory_gb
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


def model_calls(store: Store) -> dict[str, dict[str, int]]:
    """Model calls and failed calls so far per role (a token count the upstream does not offer is
    no failure)."""
    path = store.layout.usage
    try:
        return ({role: {"calls": row.get("calls", 0), "errors": row.get("errors", 0)} for role, row in read_json(path)["roles"].items()}
                if path.is_file() else {})
    except (OSError, ValueError, KeyError):
        return {}


def _tree(pid: int, created: float | None = None):
    """A process and its descendants, or nothing when it is gone (or is another process now)."""
    import psutil
    try:
        process = psutil.Process(pid)
        if created and abs(process.create_time() - created) > 2:
            return []
        return [process, *process.children(recursive=True)]
    except psutil.Error:
        return []


def machine_facts(store: Store) -> list[str]:
    """What the host is doing, measured: what the producer sessions hold in memory, the CPU, and
    which other programs hold the most memory. The desk sets the load from them."""
    import psutil
    facts = []
    sessions, seen = [], set()
    for name, item in store.assignments().items():
        process = (store.data["actors"].get(name) or {}).get("process") or {}
        if item["status"] in ("running", "new") and process.get("pid"):
            tree = [p for p in _tree(process["pid"], process.get("created")) if p.pid not in seen]
            seen.update(p.pid for p in tree)
            if tree:
                sessions.append(tree)

    def held(processes) -> tuple[float, float]:
        rss = private = 0
        for process in processes:
            try:
                info = process.memory_info()
            except psutil.Error:
                continue
            rss += info.rss
            private += getattr(info, "private", 0) or getattr(info, "vms", 0)
        return rss / 2**30, private / 2**30
    if sessions:
        totals = [held(tree) for tree in sessions]
        rss, private = sum(t[0] for t in totals), sum(t[1] for t in totals)
        facts.append(f"{len(sessions)} producer sessions hold {rss:.1f} GB of RAM and commit {private:.1f} GB "
                     f"(about {rss / len(sessions) * 1024:.0f} MB and {private / len(sessions) * 1024:.0f} MB each)")
    facts.append(f"CPU {psutil.cpu_percent(interval=0.5):.0f}%")
    by_name: Counter = Counter()
    for process in psutil.process_iter(["name", "memory_info"]):
        if process.pid in seen or not process.info.get("memory_info"):
            continue
        by_name[(process.info.get("name") or "?").removesuffix(".exe")] += process.info["memory_info"].rss
    top = ", ".join(f"{name} {size / 2**30:.1f} GB" for name, size in by_name.most_common(4))
    facts.append(f"largest other programs by RAM: {top}")
    return facts


def report(store: Store, config: Config, since: float, calls_before: dict[str, dict]) -> str:
    from trajevo.core.slots import busy, queued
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
    launched = store.layout.launch
    started = read_json(launched).get("started_at", 0) if launched.is_file() else 0
    if started > since + 60:  # the interval spans a stop: what was measured covers only the time since
        lines.append(f"The run was not producing for part of it: its supervisor started again "
                     f"{max(1, round((time.time() - started) / 60))} minutes ago.")
    live = Counter((item["direction"], item["kind"]) for item in store.assignments().values() if item["status"] in planner.LIVE)
    recent = [sub for sub in store.submissions().values() if sub.get("status") == "accepted" and sub.get("finished_at", 0) >= since]
    paused, saturated = store.data.get("paused") or {}, store.data.get("saturated") or {}
    for direction in store.directions():
        name = direction["id"]
        parts = [f"{made.get(name, 0)}/{direction['count']} (cap {planner.cap(direction, config)})",
                 f"+{accepted[name]} -{rejected[name]}"]
        rates = [sub["student"]["pass_rate"] for sub in recent if sub.get("direction") == name
                 and (sub.get("student") or {}).get("pass_rate") is not None]
        if rates:
            verdicts = Counter(sub["student"].get("verdict") for sub in recent if sub.get("direction") == name
                               and (sub.get("student") or {}).get("pass_rate") is not None)
            off = [f"{verdicts[v]} {v.replace('_', ' ')}" for v in ("too_easy", "too_hard") if verdicts[v]]
            counted_anyway = config.mode == "sft" and config.student.easy == "counted"
            parts.append(f"the student passed {sum(rates) / len(rates):.0%} of its tries on {len(rates)} accepted tasks"
                         + (f", {', '.join(off)}" + ("" if counted_anyway else " (not counted)") if off else ""))
        if reasons.get(name):
            parts.append("rejected for " + ", ".join(f"{reason} ×{count}" for reason, count in reasons[name].most_common(2)))
        at_work = [f"{live[(name, kind)]} {kind}" for kind in ("build", "derive", "adopt") if live[(name, kind)]]
        parts.append("at work: " + (", ".join(at_work) or "none"))
        if name in saturated:
            parts.append(f"saturated: {saturated[name].get('reason', '')}")
        if name in paused:
            parts.append(f"PAUSED: {paused[name].get('reason', '')}")
        lines.append(f"- {name}: " + "; ".join(parts))
    waiting = [(name, item) for name, item in store.assignments().items() if item.get("deciding")]
    if waiting:
        lines.append("Waiting for your decision (their revisions are used; their places are free meanwhile). "
                     f"`trajevo tell {store.root.name} <assignment> \"...\"` lets the same session hand in one more, with your "
                     f"advice; `trajevo end {store.root.name} <assignment> --reason \"...\"` ends it (`--drop-parent`: derive "
                     "no more from its parent). Without a word, each gets its default:")
        for name, item in waiting:
            left = max(0, round((item["deciding"]["since"] + config.assignments.decide_minutes * 60 - time.time()) / 60))
            last = max((sub for sub in store.submissions().values() if sub.get("assignment") == name),
                       key=lambda sub: sub.get("submitted_at", 0), default={})
            from trajevo.production.wiki import reason_of
            lines.append(f"- {name} ({item['kind']}{', from ' + item['parent_task'] if item.get('parent_task') else ''}): "
                         f"last revision {last.get('task', '?')} {reason_of(last) if last else ''}"
                         + (f"; {item['deciding']['near_miss']}" if item["deciding"].get("near_miss") else "")
                         + f"; default {item['deciding']['default']} in {left} min")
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
        machine.append(f"host memory {memory[0]} GB free of {memory[1]} GB")
    if commit := host_commit_gb():
        machine.append(f"commit room {commit[0]} GB of {commit[1]} GB (past the limit new processes fail, whatever RAM is free)")
    try:
        machine += machine_facts(store)
    except Exception as exc:  # the report goes out without them
        machine.append(f"(processes could not be measured: {type(exc).__name__})")
    slots = store.layout.slots
    jobs = queued(slots, "harbor", load["harbor"])
    by_kind = ", ".join(f"{count} {name}" for name, count in sorted(jobs["labels"].items()))
    machine.append(f"trials {busy(slots, 'trial', load['trials'])}/{load['trials']}, "
                   f"Harbor jobs {jobs['running']}/{jobs['limit']}" + (f" ({by_kind})" if by_kind else ""))
    unscored = sum(item.get("status") == "unscored" and item.get("finished_at", 0) >= since for item in store.submissions().values())
    if unscored:
        machine.append(f"{unscored} submissions unscored")
    interval = []
    for role, now_ in sorted(model_calls(store).items()):
        before = calls_before.get(role, {})
        calls, errors = now_["calls"] - before.get("calls", 0), now_["errors"] - before.get("errors", 0)
        if calls > 0:
            interval.append(f"{role} {calls - errors}/{calls} ok")
    machine.append("model calls in the interval: " + (", ".join(interval) if interval else "none"))
    lines.append("Machine: " + "; ".join(machine) + ".")
    lines.append("Steer from this: raise the load (`trajevo load`) while places are short and the machine and the model "
                 "service keep up, lower it when memory runs short or calls fail; guide or drop a direction that does not "
                 "produce, give more share to one that does (`trajevo plan`), add a direction when the target is out of reach.")
    return "\n".join(lines)
