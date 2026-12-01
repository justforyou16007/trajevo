"""What a run's exported data is made of, for the progress page and `trajevo status`: where its
tasks come from, and how its records are spread (tool calls, turns, reasoning, the context in
tokens as the rollout model counted them, and the model's tool calls against the reference's)."""
from __future__ import annotations

from collections import Counter
import statistics

from trajevo.core.config import Config
from trajevo.core.state import Store

# Bins of each spread: (label, low, high), both ends included; high None is open.
TOOL_CALLS = [("0", 0, 0), ("1–10", 1, 10), ("11–20", 11, 20), ("21–30", 21, 30), ("31–40", 31, 40), ("41–50", 41, 50), ("51+", 51, None)]
USER_TURNS = [("0", 0, 0), ("1–2", 1, 2), ("3–5", 3, 5), ("6–10", 6, 10), ("11+", 11, None)]
TURNS = [("1–10", 1, 10), ("11–20", 11, 20), ("21–30", 21, 30), ("31–40", 31, 40), ("41+", 41, None)]
REASONING = [("0–500", 0, 500), ("501–1k", 501, 1000), ("1k–2k", 1001, 2000), ("2k–4k", 2001, 4000), ("4k–8k", 4001, 8000),
             ("8k+", 8001, None)]
TOKENS = [("≤8k", 0, 8000), ("8k–16k", 8001, 16000), ("16k–32k", 16001, 32000), ("32k–64k", 32001, 64000),
          ("64k–128k", 64001, 128000), ("128k+", 128001, None)]
RATIO = [("<1", 0, 0.999), ("1–1.25", 1, 1.25), ("1.25–1.5", 1.2501, 1.5), ("1.5–2", 1.5001, 2), ("2–3", 2.0001, 3), ("3+", 3.0001, None)]


def spread(values: list[float], bins: list[tuple]) -> dict | None:
    if not values:
        return None
    ordered = sorted(values)
    return {"n": len(values), "median": round(statistics.median(ordered), 2), "mean": round(statistics.mean(ordered), 2),
            "p90": ordered[int(0.9 * (len(ordered) - 1))], "max": ordered[-1],
            "bins": [[label, sum(low <= value and (high is None or value <= high) for value in values)] for label, low, high in bins]}


def origin(record: dict, kinds: dict[str, str]) -> str:
    """Where a record's task comes from: a library task tried again, or the kind of assignment that made it."""
    return "reuse" if record["meta"].get("reused") else kinds.get(record["meta"].get("assignment") or "", "other")


def measures(records: list[dict], submissions: dict) -> dict[str, list[float]]:
    found: dict[str, list[float]] = {"tool_calls": [], "assistant_turns": [], "user_turns": [], "reasoning_per_reply": [],
                                     "tokens": [], "calls_over_reference": []}
    for record in records:
        messages = [m for segment in record["segments"] for m in segment["messages"]]
        replies = [m for m in messages if m.get("role") == "assistant"]
        calls = record["meta"].get("tool_calls")
        if calls is None:
            calls = sum(len(m.get("tool_calls") or []) for m in replies)
        found["tool_calls"].append(calls)
        found["assistant_turns"].append(len(replies))
        found["user_turns"].append(record["meta"].get("user_turns") or 0)
        found["reasoning_per_reply"] += [len(m.get("reasoning_content") or "") for m in replies]
        if (record["meta"].get("tokens") or {}).get("context"):
            found["tokens"].append(record["meta"]["tokens"]["context"])
        reference = ((submissions.get(record["meta"]["task"]) or {}).get("oracle") or {}).get("agent_tool_calls")
        if reference:
            found["calls_over_reference"].append(round(calls / reference, 3))
    return found


def profile(store: Store, config: Config, records: list[dict]) -> dict:
    submissions = store.submissions()
    kinds = {name: item.get("kind", "") for name, item in store.assignments().items()}
    origins = Counter(origin(record, kinds) for record in records)
    tasks = Counter(origin(record, kinds) for record in {r["meta"]["task"]: r for r in records}.values())
    environments: dict[str, set] = {"reused": set(), "made": set()}
    for record in records:
        if record["meta"].get("environment"):
            environments["reused" if record["meta"].get("reused") else "made"].add(record["meta"]["environment"])
    directions = Counter("reuse" if item.get("reuse") else "library_world" if item.get("world") else "own_world"
                         for item in store.directions())
    found = measures(records, submissions)
    bins = {"tool_calls": TOOL_CALLS, "assistant_turns": TURNS, "user_turns": USER_TURNS, "reasoning_per_reply": REASONING,
            "tokens": TOKENS, "calls_over_reference": RATIO}
    by_origin = {}
    for name in sorted(origins):
        mine = measures([r for r in records if origin(r, kinds) == name], submissions)
        by_origin[name] = {metric: round(statistics.median(values), 2) for metric, values in mine.items() if values}
    return {"sources": {"tasks": dict(tasks), "records": dict(origins),
                        "records_per_task": round(len(records) / max(1, sum(tasks.values())), 2),
                        "environments": {key: len(value) for key, value in environments.items()},
                        "directions": dict(directions)},
            "spreads": {metric: spread(values, bins[metric]) for metric, values in found.items()},
            "by_origin": by_origin}
