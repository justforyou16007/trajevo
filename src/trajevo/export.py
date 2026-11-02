"""Strictly passed solver trials become complete trajectories, then SFT segments."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import hashlib
import json
from pathlib import Path

from trajevo.config import Config
from trajevo.fsutil import copy_tree, read_json, write_json, write_jsonl
from trajevo.state import Store
from trajevo.leakage import contains_benchmark_label
from trajevo.targets import balanced_sft, scenario_targets
from trajevo.trajectory import TRAINABLE_KINDS, build_segments, call_stats, corrupt_lines, load_entries, rollout_issues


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


def private_values(store: Store, config: Config) -> list[str]:
    values = [e.api_key.get_secret_value() for e in config.endpoints.values() if e.api_key]
    access = store.root / "private/access.json"
    issued = store.root / "private/issued.json"
    connections = [read_json(path).get("password", "") for path in (store.root / "private").glob("*-connection.json")]
    return values + connections + (list(read_json(access).values()) if access.exists() else []) + (list(read_json(issued).values()) if issued.exists() else [])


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
        # Includes the entire system prompt/tool schema, not just assistant output.
        if config.export.tokenizer:
            from tokenizers import Tokenizer
            count = len(Tokenizer.from_file(config.export.tokenizer).encode(text).ids)
        else:
            count = len(text.encode("utf-8"))  # conservative byte upper bound, never called an exact token count
        if count > config.export.max_tokens:
            problems.append("training context exceeds configured length")
    return retained, sorted(set(problems))


def collect(store: Store, config: Config) -> tuple[list[dict], list[dict], Counter]:
    records, rollouts, rejected, seen = [], [], Counter(), set()
    secrets = private_values(store, config)
    for key, submission in sorted(store.data["submissions"].items()):
        evaluation = submission.get("evaluation", {})
        for index, attempt in enumerate(evaluation.get("attempts", [])):
            meta = {"task": key, "scenario": submission["scene"], "attempt": index,
                    "trial": attempt.get("trial"), "model": config.role("solver").model}
            rollouts.append({"meta": meta, **attempt})
            if not evaluation.get("accepted") or not attempt.get("graded") or not attempt.get("passed"):
                continue
            segments, problems = trajectory(attempt, config, secrets)
            if problems or not segments:
                rejected.update(problems or ["no trainable segments"])
                continue
            identity = fingerprint(segments)
            if identity in seen:
                rejected["duplicate trajectory"] += 1
                continue
            seen.add(identity)
            records.append({"id": identity, "meta": meta, "segments": segments})
    return records, rollouts, rejected


def export_run(store: Store, config: Config) -> dict:
    usage_report(store)
    records, rollouts, rejected = collect(store, config)
    scenes = store.data["scenes"]
    expected = scenario_targets([s["id"] for s in scenes], store.data["target"],
                                {s["id"]: s.get("expected_trajectories") for s in scenes})
    chosen = balanced_sft(records, store.data["target"], expected)
    out = store.root / "export"
    out.mkdir(exist_ok=True)
    for key in sorted({r["meta"]["task"] for r in chosen}):
        destination = out / "tasks" / key
        if not destination.exists():
            copy_tree(Path(store.data["submissions"][key]["snapshot"]), destination)
    write_jsonl(out / "trajectories.jsonl", chosen)
    write_jsonl(out / "rollouts.jsonl", rollouts)
    count = write_jsonl(out / "sft.jsonl", ({"messages": segment["messages"], "tools": segment["tools"],
        "meta": {**record["meta"], "trajectory_id": record["id"], "segment": index, "kind": segment["kind"]}}
        for record in chosen for index, segment in enumerate(record["segments"])))
    if config.export.pairs:
        pairs = []
        for record in chosen:
            for rollout in rollouts:
                if rollout["meta"]["task"] == record["meta"]["task"] and rollout.get("graded") and not rollout.get("passed"):
                    segments, problems = trajectory(rollout, config, private_values(store, config))
                    if segments and not problems:
                        pairs.append({"chosen": record["segments"], "rejected": segments, "meta": record["meta"]})
        write_jsonl(out / "pairs.jsonl", pairs)
    counts = Counter(r["meta"]["scenario"] for r in chosen)
    target = store.data["target"]
    summary = {"target_trajectories": target, "eligible_trajectories": len(records), "n_trajectories": len(chosen),
        "sft_records": count, "target_reached": target is not None and len(chosen) >= target,
        "remaining_trajectories": max(0, target - len(chosen)) if target is not None else None,
        "filtered": dict(rejected), "scenarios": {s["id"]: {"expected": expected[s["id"]], "actual": counts[s["id"]]} for s in scenes},
        "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
        "cost_note": "Endpoint prices are unknown; raw usage is recorded separately, never treated as free."}
    write_json(out / "summary.json", summary)
    return summary
