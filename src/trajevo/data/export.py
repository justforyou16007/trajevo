"""Accepted tasks become complete trajectories, then SFT records. Only verdicts that match the run's
ledger count; a task counts once, by its latest accepted revision."""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import time

from trajevo.core.config import Config
from trajevo.core.fsutil import copy_tree, read_json, remove_tree, write_json, write_jsonl
from trajevo.core.secrets import Credentials, credentials, run_secrets
from trajevo.core.state import Store
from trajevo.evaluation.leakage import contains_benchmark_label
from trajevo.data.trajectory import (TRAINABLE_KINDS, Loaded, build_segments, call_stats, corrupt_lines, failed_call_ids, failed_turns,
                                     load, rollout_issues, sizes, usage_tokens)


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


def _empty_usage_row() -> dict:
    return {"calls": 0, "errors": 0, "latency_s": 0, "calls_without_usage": 0, "usage": {}}


def _count(roles: dict[str, dict], entry: dict) -> None:
    role = entry.get("endpoint", "unknown")
    row = roles.setdefault(role, _empty_usage_row())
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
        try:
            stamp = [path.stat().st_size, path.stat().st_mtime_ns]
            known = cache.get(name)
            files[name] = known if known and known["stamp"] == stamp else {"stamp": stamp, "roles": _file_usage(path)}
        except FileNotFoundError:
            continue  # a trial bought again renames its recording while this export reads it; its new name is counted next time
        for role, part in files[name]["roles"].items():
            row = roles.setdefault(role, _empty_usage_row())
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


def trajectory(attempt: dict, config: Config, secrets: Credentials, loaded: Loaded | None = None,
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
        if secrets.found(text):
            problems.append("credential in model context")
        if contains_benchmark_label(text, config.leakage.source_labels):
            problems.append("source label in model context")
    return retained, sorted(set(problems))


def failed_calls(attempt: dict, loaded: Loaded, track: str) -> set[str] | None:
    """The ids of an attempt's tool calls that failed, or None when its recording cannot say: a
    harness trial lists them in its result, an Anthropic recording marks them."""
    failed = failed_call_ids(loaded)
    known = any(entry.get("protocol") == "anthropic" for entry in loaded)
    if track == "harness":
        result = Path(attempt.get("trial") or "") / "out" / "result.json"
        try:
            listed = read_json(result).get("failed_calls") if result.is_file() else None
        except (OSError, ValueError):
            listed = None
        if isinstance(listed, list):  # a trial run before 1.1.0 has none
            known = True
            failed |= {str(ident) for ident in listed}
    return failed if known else None


def make_record(attempt: dict, config: Config, secrets: Credentials, loaded: Loaded | None, track: str) -> tuple[dict | None, list[str]]:
    """The training record of a try that passed, made once when the try is judged: its trainable
    segments with their sizes and failed calls, the tokens its model counted, its fingerprint; or
    None and why it may not be trained on (credentials, source labels, a broken recording)."""
    segments, problems = trajectory(attempt, config, secrets, loaded, track)
    if problems or not segments:
        return None, problems or ["no trainable context"]
    loaded = load(Path(attempt["log"])) if loaded is None else loaded
    failed = failed_calls(attempt, loaded, track)
    for segment in segments:
        segment["sizes"] = sizes(segment["messages"])
        if failed is not None:
            segment["failed_call_turns"] = failed_turns(segment["messages"], failed)
    return {"fingerprint": fingerprint(segments), "segments": segments, "tokens": usage_tokens(loaded)}, []


def record_path(store: Store, key: str, index: int) -> Path:
    """Where a passing try's record is kept, beside its verdict."""
    return store.layout.evaluations / key / f"solver-{index + 1:03}.record.json"


def _trained(store: Store, config: Config, secrets, good: set[str], seen: set[str], rejected: Counter,
             item: dict, key: str, index: int, attempt: dict, meta: dict) -> dict | None:
    """The record of a passing try, as made when it was judged; checked then, it is trusted now.
    A try judged before records were kept has its record made here, once."""
    path = record_path(store, key, index)
    try:
        raw = path.read_bytes()
        if attempt.get("training_record_sha256") and hashlib.sha256(raw).hexdigest() != attempt["training_record_sha256"]:
            rejected["training record changed after evaluation"] += 1
            return None
        record = json.loads(raw)
    except FileNotFoundError:
        log = Path(attempt.get("log") or "")
        record, issues = make_record(attempt, config, secrets(), load(log) if log.is_file() else None, item["track"])
        if record is None:
            rejected.update(issues)
            return None
        write_json(path, record)
    limit = config.export.max_reasoning_chars
    if limit is not None and any(len(message.get("reasoning_content") or "") > limit for segment in record["segments"]
                                 for message in segment["messages"] if message.get("role") == "assistant"):
        rejected["reasoning longer than export.max_reasoning_chars"] += 1
        return None
    if record["fingerprint"] in seen:
        rejected["duplicate trajectory"] += 1
        return None
    seen.add(record["fingerprint"])
    return {"id": record["fingerprint"], "meta": {**meta, **({"tokens": record["tokens"]} if record.get("tokens") else {})},
            "segments": record["segments"]}


def collect(store: Store, config: Config, final: bool = False) -> tuple[list[dict], list[dict], Counter, list[str], set[str]]:
    """The run's trainable records, one for every try of the model that passed; every try as a
    rollout; why records were left out; ledger problems; the verdict files trusted. In SFT mode the model's pass rate labels a
    record (`pass_rate`, `counted`) and never keeps a verified trajectory out; in RL mode a task
    outside the band is no data. A `final` export checks every verdict file against the ledger."""
    from trajevo.production.ledger import accepted, trusted
    records, rollouts, rejected, seen = [], [], Counter(), set()
    held: list[Credentials] = []
    def secrets() -> Credentials:  # only for a record not made at judging
        if not held:
            held.append(credentials(run_secrets(store.root, config)))
        return held[0]
    good, problems = trusted(store, files=final)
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
        if item.get("uncounted") and config.mode == "rl":
            rejected["outside the model's pass-rate band"] += 1
            continue
        found = item.get("difficulty") or {}
        common = {"task": key, "direction": item["direction"], "track": item["track"], "environment": item.get("environment"),
                  "assignment": item.get("assignment"), "parent": store.assignments().get(item.get("assignment"), {}).get("parent"),
                  **({"reused": item["reused"]} if item.get("reused") else {}),
                  "counted": not item.get("uncounted"),
                  **({"pass_rate": found["pass_rate"]} if found.get("pass_rate") is not None else {}),
                  "reasoning_effort": item.get("reasoning_effort")}  # none: the model's default
        for index, attempt in enumerate(item.get("attempts", [])):
            meta = {**common, "attempt": index, "model": config.role("solver").model,
                    "tool_calls": attempt.get("agent_tool_calls"), "user_turns": attempt.get("user_turns")}
            if attempt.get("graded") and f"evaluations/{key}/solver-{index + 1:03}.json" not in good:
                rejected["trial verdict not in the ledger"] += 1
                continue  # neither its record nor its rollout
            rollouts.append({"meta": meta, **{k: v for k, v in attempt.items() if k != "log"}})
            if not attempt.get("graded") or not attempt.get("passed") or attempt.get("trajectory_problems"):
                continue
            record = _trained(store, config, secrets, good, seen, rejected, item, key, index, attempt, meta)
            if record:
                records.append(record)
    return records, rollouts, rejected, problems, good


def export_inputs(store: Store, config: Config) -> str:
    """What an export is made of: the ledger (every verdict the host writes is appended to it), the
    plan's directions and target, and the settings that shape it. An export of the same inputs is
    the same export, so the supervisor does not write it again (`Supervisor.export`)."""
    stamps = []
    for path in (store.layout.ledger, store.layout.directions, store.layout.target):
        try:
            stat = path.stat()
            stamps.append([path.name, stat.st_size, stat.st_mtime_ns])
        except FileNotFoundError:
            stamps.append([path.name, None, None])
    settings = {"mode": config.mode, "export": config.export.model_dump(mode="json"), "solver": config.role("solver").model}
    return hashlib.sha256(json.dumps([stamps, settings], sort_keys=True).encode()).hexdigest()


def export_run(store: Store, config: Config, final: bool = False) -> dict:
    """Write the run's export, one writer at a time. A `final` one (when the run stops, `trajevo
    export`) also checks every verdict file against the ledger and hashes every exported file."""
    from filelock import FileLock
    with FileLock(str(store.layout.lock("export")), timeout=3600):
        return _export_run(store, config, final)


def _export_run(store: Store, config: Config, final: bool) -> dict:
    usage_report(store)
    records, rollouts, rejected, problems, good = collect(store, config, final)
    out = store.layout.export
    out.mkdir(exist_ok=True)
    try:  # the hashes of files copied by earlier exports: a copied task or environment never changes
        earlier = {} if final else read_json(out / "manifest.json").get("files") or {}
    except (OSError, ValueError):
        earlier = {}
    (out / "manifest.json").unlink(missing_ok=True)  # until it is written again, the export is incomplete
    copied: set[str] = set()
    keys = sorted({r["meta"]["task"] for r in records})
    rl_keys = counted_tasks(store) if config.mode == "rl" else []
    for key in sorted({*keys, *rl_keys}):
        destination = out / "tasks" / key
        if not destination.exists():
            copy_tree(store.layout.tasks / key, destination)
            copied.add(f"tasks/{key}")
    # A harness task needs the environment it ran on to run again.
    environments = sorted({r["meta"]["environment"][:16] for r in records if r["meta"].get("environment")})
    for name in environments:
        destination = out / "environments" / name
        if not destination.exists():
            copy_tree(store.layout.environments / name, destination)
            copied.add(f"environments/{name}")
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
            copied.add(f"bases/{name}")
        write_json(out / "bases" / f"{name}.json", {"tag": record["tag"], "digest": record["digest"]})
    for stale in (out / "bases").glob("*") if (out / "bases").is_dir() else []:
        if stale.name.split(".")[0] not in used:
            remove_tree(stale) if stale.is_dir() else stale.unlink()
    known = {path: entry for path, entry in earlier.items()
             if path.split("/")[0] in ("tasks", "environments", "bases") and path.count("/") >= 2
             and "/".join(path.split("/")[:2]) not in copied}
    for name in ("trajectories.jsonl", "rollouts.jsonl", "rl_tasks.jsonl", "rl_rollouts.jsonl", "sft.jsonl"):
        known[name] = {}  # hashed as they are written
    write_jsonl(out / "trajectories.jsonl", records, known["trajectories.jsonl"])
    write_jsonl(out / "rollouts.jsonl", rollouts, known["rollouts.jsonl"])
    rl = {}
    if config.mode == "rl":
        tasks_index, rl_rollouts, rl_issues = rl_data(store, config, rl_keys, good)
        write_jsonl(out / "rl_tasks.jsonl", tasks_index, known["rl_tasks.jsonl"])
        write_jsonl(out / "rl_rollouts.jsonl", rl_rollouts, known["rl_rollouts.jsonl"])
        rl = {"rl_tasks": len(tasks_index), "rl_rollouts": len(rl_rollouts), "rl_rollout_problems": dict(rl_issues)}
    else:
        for name in ("rl_tasks.jsonl", "rl_rollouts.jsonl"):
            (out / name).unlink(missing_ok=True)
    count = write_jsonl(out / "sft.jsonl", sft_lines(records), known["sft.jsonl"])
    # The run's tasks are the ones it counts; a task the model finds easy is exported, not counted.
    tasks = Counter(record["meta"]["direction"] for record in {r["meta"]["task"]: r for r in records if r["meta"]["counted"]}.values())
    trajectories = Counter(record["meta"]["direction"] for record in records)
    directions = {item["id"]: {"count": item.get("count"), "accepted_tasks": tasks[item["id"]], "trajectories": trajectories[item["id"]]}
                  for item in store.directions()}
    target = store.target() or None
    summary = {"target_tasks": target, "accepted_tasks": sum(tasks.values()), "n_trajectories": len(records), "sft_records": count,
               "uncounted_trajectories": sum(not r["meta"]["counted"] for r in records),
               "sizes": mean_sizes(records) if records else {},
               "profile": profile(store, config, records),
               "target_reached": bool(target) and sum(tasks.values()) >= target,
               "directions": directions, "filtered": dict(rejected), "ledger_problems": problems,
               **rl, "elapsed_s": store.data.get("elapsed_s", 0), "cost_usd": None,
               "cost_note": "Endpoint prices are unknown; raw usage is recorded separately, never treated as free."}
    write_json(out / "summary.json", summary)
    write_manifest(store, out, {name: entry for name, entry in known.items() if entry})
    return summary


def profile(store: Store, config: Config, records: list[dict]) -> dict:
    from trajevo.data.profile import profile as build
    return build(store, config, records)


def sft_lines(records: list[dict]):
    """One line per trainable segment: its messages and tools, and the record's meta with the segment's
    sizes and, where the recording tells, the assistant turns holding a failed tool call."""
    for record in records:
        for index, segment in enumerate(record["segments"]):
            yield {"messages": segment["messages"], "tools": segment["tools"],
                   "meta": {**record["meta"], "trajectory_id": record["id"], "segment": index, "kind": segment["kind"],
                            **{name: segment[name] for name in ("sizes", "failed_call_turns") if name in segment}}}


def mean_sizes(records: list[dict]) -> dict[str, float]:
    """The average sizes of a set of records' trajectories, all their segments together."""
    totals: Counter = Counter()
    for record in records:
        for segment in record["segments"]:
            totals.update(segment.get("sizes") or {})
    return {name: round(value / len(records), 1) for name, value in sorted(totals.items())}


WITHHELD = ("credential in model context", "source label in model context")


def counted_tasks(store: Store) -> list[str]:
    """The revisions the run counts (accepted, matching the ledger, the latest of each task, neither a
    seed nor uncounted): an RL run exports these, whatever became of the solver's trajectory."""
    from trajevo.production import assignments
    return sorted(key for items in assignments.pool(store).values() for key, _ in assignments.made(store, items))


def rl_data(store: Store, config: Config, keys: list[str], good: set[str] | None = None) -> tuple[list[dict], list[dict], Counter]:
    """RL mode: an index of the exported Harbor tasks with the model's pass rate on each, and every
    one of its tries as a rollout (its whole model context where the recording allows, its reward,
    and why its context is missing when it is)."""
    secrets = credentials(run_secrets(store.root, config))
    tasks, rollouts, issues = [], [], Counter()
    for key in keys:
        item = store.submission(key) or {}
        found = item.get("difficulty") or {}
        tasks.append({"task": key, "path": f"tasks/{key}", "direction": item.get("direction"), "track": item.get("track"),
                      "model": found.get("model"), "tries": found.get("tries"), "passed": found.get("passed"),
                      "pass_rate": found.get("pass_rate")})
        for index, attempt in enumerate(item.get("attempts") or []):
            if not attempt.get("graded"):
                continue
            if good is not None and f"evaluations/{key}/solver-{index + 1:03}.json" not in good:
                issues["trial verdict not in the ledger"] += 1
                continue
            segments, problems = trajectory(attempt, config, secrets, track=item.get("track", "harbor"))
            issues.update(problems)
            if any(problem in WITHHELD for problem in problems):
                segments = []  # its reward and why stay; a credential or a source label never leaves the run
            rollouts.append({"task": key, "attempt": index, "model": found.get("model"),
                             "reward": 1 if attempt.get("passed") else 0, "score": attempt.get("score"),
                             "rewards": attempt.get("rewards"), "stop_reason": attempt.get("stop_reason"),
                             "tool_calls": attempt.get("agent_tool_calls"), "problems": problems, "segments": segments})
    return tasks, rollouts, issues


def file_hashes(out: Path, known: dict[str, dict] | None = None) -> dict[str, dict]:
    """The size and hash of every file of an export but its manifest; `known` holds those already
    known: files copied unchanged from an export already checked, or hashed as they were written."""
    known = known or {}
    return {path.relative_to(out).as_posix(): known.get(path.relative_to(out).as_posix())
            or {"bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            for path in sorted(out.rglob("*")) if path.is_file() and path != out / "manifest.json"}


def write_manifest(store: Store, out: Path, known: dict[str, dict] | None = None) -> None:
    """`manifest.json`, written last: what made this export (the TrajEvo version and run format, the
    run and its configuration, the harness that ran the trials) and the size and hash of every file
    of it. An export without a manifest, or whose files do not match it, is still being written."""
    from trajevo import __version__
    from trajevo.agents.deployment import ASSETS, RUNTIME_IMAGE
    from trajevo.core.state import RUN_FORMAT, tree_digest
    files = file_hashes(out, known)
    write_json(out / "manifest.json", {
        "trajevo": __version__, "run_format": RUN_FORMAT, "run": store.root.name, "run_id": store.data["id"],
        "config_sha256": store.data.get("config_sha256"), "written_at": time.time(),
        # The harness installed when exporting; trials of a run that spans upgrades may have used an earlier one.
        "installed_harness_sha256": tree_digest(ASSETS / "harness", ("__pycache__",)), "runtime_image": RUNTIME_IMAGE,
        "files": files})
