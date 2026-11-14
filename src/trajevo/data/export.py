"""Accepted tasks become complete trajectories, then SFT records. Only verdicts that match the run's
ledger count; a task counts once, by its latest accepted revision."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import time

from trajevo.core.config import Config
from trajevo.core.fsutil import copy_tree, read_json, remove_tree, write_json, write_jsonl
from trajevo.core.secrets import run_secrets
from trajevo.core.state import Store
from trajevo.evaluation.leakage import contains_benchmark_label
from trajevo.data.trajectory import TRAINABLE_KINDS, Loaded, build_segments, call_stats, corrupt_lines, load, rollout_issues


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


def _count(roles: dict[str, dict], entry: dict) -> None:
    role = entry.get("endpoint", "unknown")
    row = roles.setdefault(role, {"calls": 0, "errors": 0, "latency_s": 0, "calls_without_usage": 0, "usage": {}})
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
        stamp = [path.stat().st_size, path.stat().st_mtime_ns]
        known = cache.get(name)
        files[name] = known if known and known["stamp"] == stamp else {"stamp": stamp, "roles": _file_usage(path)}
        for role, part in files[name]["roles"].items():
            row = roles.setdefault(role, {"calls": 0, "errors": 0, "latency_s": 0, "calls_without_usage": 0, "usage": {}})
            for name in ("calls", "errors", "latency_s", "calls_without_usage"):
                row[name] += part[name]
            for name, value in part["usage"].items():
                row["usage"][name] = row["usage"].get(name, 0) + value
    write_json(cache_path, files)
    result = {"roles": roles, "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
              "note": "Usage counters retain provider names; nested/cache counters may overlap. Pricing is not configured."}
    write_json(store.layout.usage, result)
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


@lru_cache(maxsize=4)
def tokenizer(path: str):
    from tokenizers import Tokenizer
    return Tokenizer.from_file(path)


def trajectory(attempt: dict, config: Config, secrets: list[str], loaded: Loaded | None = None,
               track: str = "harbor") -> tuple[list[dict], list[str]]:
    """The trainable segments of a solver attempt and why it may not be trained on; `loaded` is
    its recording when the caller has read it already."""
    log = Path(attempt.get("log", ""))
    if not log.is_file():
        return [], ["missing recorded model context"]
    if attempt.get("record_sha256") and hashlib.sha256(log.read_bytes()).hexdigest() != attempt["record_sha256"]:
        return [], ["model recording changed after evaluation"]
    loaded = load(log) if loaded is None else loaded  # read once for every check below
    if corrupt_lines(loaded):
        return [], ["incomplete recording"]
    stats = call_stats(loaded)
    if stats["unsupported_protocols"] or any(e.get("missing_response_history") or e.get("missing_request_base")
                                             for e in loaded):
        return [], ["unsupported or missing model context"]
    segments = build_segments(loaded, config.export.compaction_markers, one_conversation=track == "harness")
    problems = rollout_issues(segments)
    retained = [asdict(s) for s in segments if s.kind in TRAINABLE_KINDS]
    for segment in retained:
        text = json.dumps(segment, ensure_ascii=False)
        if any(secret and secret in text for secret in secrets):
            problems.append("credential in model context")
        if contains_benchmark_label(text, config.leakage.source_labels):
            problems.append("source label in model context")
        if config.export.tokenizer:
            if len(tokenizer(config.export.tokenizer).encode(text).ids) > config.export.max_tokens:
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
        if item.get("seed"):
            rejected["seed from an earlier run"] += 1  # a parent here, exported by the run that made it
            continue
        if item.get("uncounted"):
            rejected["easy for the student"] += 1  # a parent here, but it teaches the student little
            continue
        student = item.get("student") or {}
        for index, attempt in enumerate(item.get("attempts", [])):
            name = f"evaluations/{key}/solver-{index + 1:03}.json"
            meta = {"task": key, "direction": item["direction"], "track": item["track"], "environment": item.get("environment"),
                    "assignment": item.get("assignment"), "parent": store.assignments().get(item.get("assignment"), {}).get("parent"),
                    "attempt": index, "model": config.role("solver").model, "tool_calls": attempt.get("agent_tool_calls"),
                    "user_turns": attempt.get("user_turns"),
                    **({"student_pass_rate": student["pass_rate"]} if student.get("pass_rate") is not None else {})}
            rollouts.append({"meta": meta, **{k: v for k, v in attempt.items() if k != "log"}})
            if not attempt.get("graded") or not attempt.get("passed") or attempt.get("trajectory_problems"):
                continue
            if name not in good:
                rejected["trial verdict not in the ledger"] += 1
                continue
            segments, issues = trajectory(attempt, config, secrets, track=item["track"])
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
    out = store.layout.export
    out.mkdir(exist_ok=True)
    (out / "manifest.json").unlink(missing_ok=True)  # until it is written again, the export is incomplete
    keys = sorted({r["meta"]["task"] for r in records})
    rl_keys = counted_tasks(store) if config.mode == "rl" else []
    for key in sorted({*keys, *rl_keys}):
        destination = out / "tasks" / key
        if not destination.exists():
            copy_tree(store.layout.tasks / key, destination)
    # A harness task needs the environment it ran on to run again.
    environments = sorted({r["meta"]["environment"][:16] for r in records if r["meta"].get("environment")})
    for name in environments:
        destination = out / "environments" / name
        if not destination.exists():
            copy_tree(store.layout.environments / name, destination)
    # The export holds what its records use and nothing else: a task superseded or filtered since goes.
    for folder, kept in (("tasks", {*keys, *rl_keys}), ("environments", set(environments))):
        for stale in (out / folder).glob("*") if (out / folder).is_dir() else []:
            if stale.is_dir() and stale.name not in kept:
                remove_tree(stale)
    # A Harbor task built on one of the run's base images needs the image's build context, and no other.
    from trajevo.production.library import run_bases
    used = {record["digest"][:12]: record for key in {*keys, *rl_keys} for record in run_bases(store, store.layout.tasks / key)}
    for name, record in used.items():
        if not (out / "bases" / name).exists():
            copy_tree(store.layout.bases / name, out / "bases" / name)
        write_json(out / "bases" / f"{name}.json", {"tag": record["tag"], "digest": record["digest"]})
    for stale in (out / "bases").glob("*") if (out / "bases").is_dir() else []:
        if stale.name.split(".")[0] not in used:
            remove_tree(stale) if stale.is_dir() else stale.unlink()
    write_jsonl(out / "trajectories.jsonl", records)
    write_jsonl(out / "rollouts.jsonl", rollouts)
    rl = {}
    if config.mode == "rl":
        tasks_index, student_rollouts, rl_issues = rl_data(store, config, rl_keys)
        write_jsonl(out / "rl_tasks.jsonl", tasks_index)
        write_jsonl(out / "rl_rollouts.jsonl", student_rollouts)
        rl = {"rl_tasks": len(tasks_index), "rl_rollouts": len(student_rollouts), "rl_rollout_problems": dict(rl_issues)}
    else:
        for name in ("rl_tasks.jsonl", "rl_rollouts.jsonl"):
            (out / name).unlink(missing_ok=True)
    count = write_jsonl(out / "sft.jsonl", ({"messages": segment["messages"], "tools": segment["tools"],
        "meta": {**record["meta"], "trajectory_id": record["id"], "segment": index, "kind": segment["kind"]}}
        for record in records for index, segment in enumerate(record["segments"])))
    tasks = Counter(record["meta"]["direction"] for record in {r["meta"]["task"]: r for r in records}.values())
    trajectories = Counter(record["meta"]["direction"] for record in records)
    directions = {item["id"]: {"count": item.get("count"), "accepted_tasks": tasks[item["id"]], "trajectories": trajectories[item["id"]]}
                  for item in store.directions()}
    target = store.target() or None
    summary = {"target_tasks": target, "accepted_tasks": sum(tasks.values()), "n_trajectories": len(records), "sft_records": count,
               "target_reached": bool(target) and sum(tasks.values()) >= target,
               "directions": directions, "filtered": dict(rejected), "ledger_problems": problems,
               **rl, "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
               "cost_note": "Endpoint prices are unknown; raw usage is recorded separately, never treated as free."}
    write_json(out / "summary.json", summary)
    write_manifest(store, out)
    return summary


WITHHELD = ("credential in model context", "source label in model context")


def counted_tasks(store: Store) -> list[str]:
    """The revisions the run counts (accepted, matching the ledger, the latest of each task, neither a
    seed nor uncounted): an RL run exports these, whatever became of the solver's trajectory."""
    from trajevo.production import assignments
    return sorted(key for items in assignments.pool(store).values() for key, _ in assignments.made(store, items))


def rl_data(store: Store, config: Config, keys: list[str]) -> tuple[list[dict], list[dict], Counter]:
    """RL mode: an index of the exported Harbor tasks with the student's pass rate on each, and every
    one of the student's tries as a rollout (its whole model context where the recording allows, its
    reward, and why its context is missing when it is)."""
    secrets = list(run_secrets(store.root, config))
    tasks, rollouts, issues = [], [], Counter()
    for key in keys:
        item = store.submission(key) or {}
        student = item.get("student") or {}
        tasks.append({"task": key, "path": f"tasks/{key}", "direction": item.get("direction"), "track": item.get("track"),
                      "student_model": student.get("model"), "tries": student.get("tries"), "passed": student.get("passed"),
                      "pass_rate": student.get("pass_rate")})
        for index, attempt in enumerate(student.get("attempts") or []):
            if not attempt.get("graded"):
                continue
            segments, problems = trajectory(attempt, config, secrets, track=item.get("track", "harbor"))
            issues.update(problems)
            if any(problem in WITHHELD for problem in problems):
                segments = []  # its reward and why stay; a credential or a source label never leaves the run
            rollouts.append({"task": key, "attempt": index, "model": student.get("model"),
                             "reward": 1 if attempt.get("passed") else 0, "score": attempt.get("score"),
                             "rewards": attempt.get("rewards"), "stop_reason": attempt.get("stop_reason"),
                             "tool_calls": attempt.get("agent_tool_calls"), "problems": problems, "segments": segments})
    return tasks, rollouts, issues


def file_hashes(out: Path, known: dict[str, dict] | None = None) -> dict[str, dict]:
    """The size and hash of every file of an export but its manifest; `known` holds those of
    files copied unchanged from an export already checked."""
    known = known or {}
    return {path.relative_to(out).as_posix(): known.get(path.relative_to(out).as_posix())
            or {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(out.rglob("*")) if path.is_file() and path != out / "manifest.json"}


def write_manifest(store: Store, out: Path) -> None:
    """`manifest.json`, written last: what made this export (the TrajEvo version and run format, the
    run and its configuration, the harness that ran the trials) and the size and hash of every file
    of it. An export without a manifest, or whose files do not match it, is still being written."""
    from trajevo import __version__
    from trajevo.agents.deployment import ASSETS, RUNTIME_IMAGE
    from trajevo.core.state import RUN_FORMAT, tree_digest
    files = file_hashes(out)
    write_json(out / "manifest.json", {
        "trajevo": __version__, "run_format": RUN_FORMAT, "run": store.root.name, "run_id": store.data["id"],
        "config_sha256": store.data.get("config_sha256"), "written_at": time.time(),
        # The harness installed when exporting; trials of a run that spans upgrades may have used an earlier one.
        "installed_harness_sha256": tree_digest(ASSETS / "harness", ("__pycache__",)), "runtime_image": RUNTIME_IMAGE,
        "files": files})
