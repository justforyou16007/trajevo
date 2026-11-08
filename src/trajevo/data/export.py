"""Accepted tasks become complete trajectories, then SFT records. Only verdicts that match the run's
ledger count; a task counts once, by its latest accepted revision."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import hashlib
import json
from pathlib import Path

from trajevo.core.config import Config
from trajevo.core.fsutil import copy_tree, write_json, write_jsonl
from trajevo.core.secrets import run_secrets
from trajevo.core.state import Store
from trajevo.evaluation.leakage import contains_benchmark_label
from trajevo.data.trajectory import TRAINABLE_KINDS, build_segments, call_stats, corrupt_lines, load_entries, rollout_issues


def usage_report(store: Store) -> dict:
    roles = {}
    for path in sorted((store.root / "private/records").glob("*.jsonl")):
        for entry in load_entries(path):
            role = entry.get("endpoint", "unknown")
            row = roles.setdefault(role, {"calls": 0, "errors": 0, "latency_s": 0, "calls_without_usage": 0, "usage": {}})
            row["calls"] += 1
            row["errors"] += int(bool(entry.get("error")) or (entry.get("status") or 0) >= 400)
            row["latency_s"] += entry.get("latency_s", 0)
            usage = entry.get("response", {}).get("usage") or {}
            row["calls_without_usage"] += int(not usage)
            def add(values, prefix=""):
                for name, value in values.items():
                    key = prefix + name
                    if isinstance(value, dict):
                        add(value, key + ".")
                    elif isinstance(value, (int, float)) and not isinstance(value, bool):
                        row["usage"][key] = row["usage"].get(key, 0) + value
            add(usage)
    result = {"roles": roles, "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
              "note": "Usage counters retain provider names; nested/cache counters may overlap. Pricing is not configured."}
    write_json(store.root / "reports/usage.json", result)
    return result


def fingerprint(segments: list[dict]) -> str:
    # Generated tool-call IDs are transport details, not trajectory diversity.
    canonical = []
    for segment in segments:
        messages = []
        for message in segment["messages"]:
            messages.append({k: v for k, v in message.items() if k not in ("tool_calls", "tool_call_id")})
            if message.get("tool_calls"):
                messages[-1]["tool_calls"] = [x.get("function") for x in message["tool_calls"]]
        canonical.append({"messages": messages, "tools": segment["tools"]})
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def trajectory(attempt: dict, config: Config, secrets: list[str]) -> tuple[list[dict], list[str]]:
    log = Path(attempt.get("log", ""))
    if not log.is_file():
        return [], ["missing recorded model context"]
    if attempt.get("record_sha256") and hashlib.sha256(log.read_bytes()).hexdigest() != attempt["record_sha256"]:
        return [], ["model recording changed after evaluation"]
    if corrupt_lines(log):
        return [], ["incomplete recording"]
    stats = call_stats(log)
    if stats["unsupported_protocols"] or any(e.get("missing_response_history") for e in load_entries(log)):
        return [], ["unsupported or missing model context"]
    segments = build_segments(log, config.export.compaction_markers)
    problems = rollout_issues(segments)
    retained = [asdict(s) for s in segments if s.kind in TRAINABLE_KINDS]
    for segment in retained:
        text = json.dumps(segment, ensure_ascii=False)
        if any(secret and secret in text for secret in secrets):
            problems.append("credential in model context")
        if contains_benchmark_label(text, config.leakage.source_labels):
            problems.append("source label in model context")
        if config.export.tokenizer:
            from tokenizers import Tokenizer
            if len(Tokenizer.from_file(config.export.tokenizer).encode(text).ids) > config.export.max_tokens:
                problems.append("training context exceeds configured length")
    return retained, sorted(set(problems))


def collect(store: Store, config: Config) -> tuple[list[dict], list[dict], Counter, list[str]]:
    from trajevo.production.ledger import accepted, trusted
    records, rollouts, rejected, seen = [], [], Counter(), set()
    secrets = list(run_secrets(store.root, config))
    good, problems = trusted(store)
    submissions = store.submissions()
    counted = {key for key, _ in accepted(store, good).values()}
    for key, item in submissions.items():
        if item.get("status") != "accepted":
            continue
        if f"submissions/{key}.json" not in good:
            rejected["verdict not in the ledger"] += 1
            continue
        if key not in counted:
            rejected["superseded revision of an accepted task"] += 1
            continue
        for index, attempt in enumerate(item.get("attempts", [])):
            name = f"evaluations/{key}/solver-{index + 1:03}.json"
            meta = {"task": key, "direction": item["direction"], "track": item["track"], "environment": item.get("environment"),
                    "assignment": item.get("assignment"), "parent": store.assignments().get(item.get("assignment"), {}).get("parent"),
                    "attempt": index, "model": config.role("solver").model, "tool_calls": attempt.get("agent_tool_calls"),
                    "user_turns": attempt.get("user_turns")}
            rollouts.append({"meta": meta, **{k: v for k, v in attempt.items() if k != "log"}})
            if not attempt.get("graded") or not attempt.get("passed") or attempt.get("trajectory_problems"):
                continue
            if name not in good:
                rejected["trial verdict not in the ledger"] += 1
                continue
            segments, issues = trajectory(attempt, config, secrets)
            if issues or not segments:
                rejected.update(issues or ["no trainable segments"])
                continue
            identity = fingerprint(segments)
            if identity in seen:
                rejected["duplicate trajectory"] += 1
                continue
            seen.add(identity)
            records.append({"id": identity, "meta": meta, "segments": segments})
    return records, rollouts, rejected, problems


def export_run(store: Store, config: Config) -> dict:
    usage_report(store)
    records, rollouts, rejected, problems = collect(store, config)
    out = store.root / "export"
    out.mkdir(exist_ok=True)
    for key in sorted({r["meta"]["task"] for r in records}):
        destination = out / "tasks" / key
        if not destination.exists():
            copy_tree(store.root / "tasks" / key, destination)
    # A harness task needs the environment it ran on to run again.
    for digest in sorted({r["meta"]["environment"] for r in records if r["meta"].get("environment")}):
        destination = out / "environments" / digest[:16]
        if not destination.exists():
            copy_tree(store.root / "environments" / digest[:16], destination)
    # A Harbor task built on one of the run's base images needs the image's build context.
    if (store.root / "bases").is_dir() and any(r["meta"].get("track") == "harbor" for r in records):
        copy_tree(store.root / "bases", out / "bases")
    write_jsonl(out / "trajectories.jsonl", records)
    write_jsonl(out / "rollouts.jsonl", rollouts)
    count = write_jsonl(out / "sft.jsonl", ({"messages": segment["messages"], "tools": segment["tools"],
        "meta": {**record["meta"], "trajectory_id": record["id"], "segment": index, "kind": segment["kind"]}}
        for record in records for index, segment in enumerate(record["segments"])))
    tasks = Counter(record["meta"]["direction"] for record in {r["meta"]["task"]: r for r in records}.values())
    trajectories = Counter(record["meta"]["direction"] for record in records)
    directions = {item["id"]: {"count": item.get("count"), "accepted_tasks": tasks[item["id"]], "trajectories": trajectories[item["id"]]}
                  for item in store.directions()}
    target = sum(item.get("count") or 0 for item in store.directions()) or None
    summary = {"target_tasks": target, "accepted_tasks": sum(tasks.values()), "n_trajectories": len(records), "sft_records": count,
               "target_reached": bool(directions) and all(d["accepted_tasks"] >= (d["count"] or 0) for d in directions.values()),
               "directions": directions, "filtered": dict(rejected), "ledger_problems": problems,
               "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
               "cost_note": "Endpoint prices are unknown; raw usage is recorded separately, never treated as free."}
    write_json(out / "summary.json", summary)
    return summary
