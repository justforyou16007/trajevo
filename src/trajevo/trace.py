"""``trajevo trace``: deterministic verdicts about a rollout's trajectory.

Merges the generation-side gateway log with the local sim log, splits the calls into
segments, checks them, and classifies the attempt:

- ``infra_error``: the gateway lost the key (restart); the turn budget ran out while the
  serving side was failing; nothing reached the model; the last model call failed on the
  serving side; the log may be incomplete; or an unsupported protocol
- ``timeout``: the student used up its turn budget (a killed turn may leave a request in
  flight, so this is decided before log completeness)
- ``cli_failed``: the CLI failed for reasons on the agent's side (incl. 4xx answers)
- ``ok``: otherwise

Whether to retry is the operator's decision; a retry is a new rollout id ``<id>-retry<N>``,
and ``--stats`` groups attempts by their base id.
"""

from __future__ import annotations

import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from trajevo.config import Config
from trajevo.storage import read_json, write_json, write_text_exact
from trajevo.trajectory import (
    Segment,
    build_segments,
    call_stats,
    corrupt_lines,
    dialogue_stats,
    render_transcript,
    rollout_issues,
    summarize,
    unparsed_pattern,
)

OK, TIMEOUT, CLI_FAILED, INFRA_ERROR = "ok", "timeout", "cli_failed", "infra_error"
AGENT_STATUSES = frozenset({OK, TIMEOUT, CLI_FAILED})
LOG_FILES = ("gateway.jsonl", "sim.jsonl")
DIALOGUE_FILE = "dialogue.jsonl"
RESULT_MANIFEST = ".bundle.json"  # written by `trajevo bundle unpack --kind result`
_RETRY = re.compile(r"^(?P<base>.+)-retry(?P<n>\d+)$")


def rollout_logs(rollout_dir: Path) -> list[Path]:
    return [rollout_dir / name for name in LOG_FILES if (rollout_dir / name).exists()]


def task_of(rollout_dir: Path) -> Path | None:
    """The task dir of a local rollout dir (``<task>/rollouts/<id>``), if laid out that way."""
    return rollout_dir.parent.parent if rollout_dir.parent.name == "rollouts" else None


def classify(session: dict[str, Any] | None, stats: dict[str, Any], issues: list[str]) -> tuple[str, str]:
    """(status, reason)."""
    if session is None:
        return INFRA_ERROR, "no session record"
    closed = session.get("closed")
    if closed is None:
        return INFRA_ERROR, "session was never closed"
    if closed.get("registration_lost"):
        return INFRA_ERROR, "the gateway lost the session's key (restart?)"
    turns = session.get("turns") or []
    if any(t.get("timed_out") for t in turns):
        # calls cut off by the kill at the end of the budget do not count as serving failures
        if stats["n_ok"] == 0 or stats["last_completed_infra_failed"]:
            return INFRA_ERROR, f"turn budget ran out while the serving side was failing ({stats['last_error']})"
        return TIMEOUT, "turn budget used up"
    if not closed.get("drained", False):
        return INFRA_ERROR, "gateway log may be incomplete (requests still in flight at close)"
    if stats["unsupported_protocols"]:
        return INFRA_ERROR, f"unsupported protocols {stats['unsupported_protocols']}"
    if stats["n_ok"] == 0:
        return INFRA_ERROR, "no model call succeeded"
    if stats["last_infra_failed"]:
        return INFRA_ERROR, f"last model call failed on the serving side ({stats['last_error']})"
    if not turns:
        return INFRA_ERROR, "no turn was run"
    if any(t.get("returncode") not in (0, None) or t.get("is_error") for t in turns):
        return CLI_FAILED, "CLI reported a failure"
    if "no main segment" in issues:
        return INFRA_ERROR, "no main trajectory in the log"
    return OK, ""


def analyse(config: Config, rollout_dir: Path) -> tuple[dict[str, Any], list[Segment]]:
    """Recompute everything from the raw logs (never trusts an earlier trace.json)."""
    markers = config.require_compaction_markers()
    logs = rollout_logs(rollout_dir)
    segments = build_segments(logs, markers, unparsed_pattern(config.require_environment().unparsed_tool_call_patterns))
    stats = call_stats(logs, kinds=("rollout",))
    dialogue = dialogue_stats(logs, config.rollout.sim_done_marker, rollout_dir / DIALOGUE_FILE)
    session_path = rollout_dir / "session.json"
    session = read_json(session_path) if session_path.exists() else None
    task_dir = task_of(rollout_dir)
    conversation = task_dir is not None and (task_dir / "user_sim.md").is_file()
    issues = rollout_issues(segments, dialogue, config.rollout.max_turns, conversation)
    bad = corrupt_lines(logs)
    if bad:
        issues.append(f"log has {bad} unreadable line(s)")
    issues.extend(workspace_issues(rollout_dir, session))
    status, reason = classify(session, stats, issues)
    report = {
        "rollout": rollout_dir.name,
        "status": status,
        "reason": reason,
        "exportable": status == OK and not issues,
        "issues": issues,
        "calls": stats,
        "dialogue": dialogue,
        "summary": summarize(segments),
        "harness": (session or {}).get("harness"),
        "task_sha256": (session or {}).get("task_sha256"),
    }
    return report, segments


def workspace_issues(rollout_dir: Path, session: dict[str, Any] | None) -> list[str]:
    """The final workspace the judge sees must be the whole one: entries that could not be
    copied at close, or were not brought back (other than links), make it incomplete."""
    issues = []
    uncopied = ((session or {}).get("closed") or {}).get("uncopied") or []
    if uncopied:
        issues.append(f"workspace_incomplete: unreadable at close {uncopied[:5]}")
    manifest = rollout_dir / RESULT_MANIFEST
    skipped = read_json(manifest).get("skipped", {}) if manifest.exists() else {}
    for reason, paths in sorted(skipped.items()):
        if paths and reason != "links":  # links are listed in the manifest; their targets ship if inside
            issues.append(f"workspace_incomplete: {reason} not brought back {paths[:5]}")
    return issues


def trace_rollout(config: Config, rollout_dir: Path) -> dict[str, Any]:
    report, segments = analyse(config, rollout_dir)
    write_json(rollout_dir / "trace.json", {**report, "segments": [asdict(s) for s in segments]})
    write_text_exact(rollout_dir / "transcript.md", render_transcript(segments))  # judges get these exact bytes
    return report


def _base(rollout_dir: Path) -> str:
    match = _RETRY.match(rollout_dir.name)
    name = match.group("base") if match else rollout_dir.name
    return f"{rollout_dir.parent.as_posix()}/{name}"


def stats_over(config: Config, rollout_dirs: list[Path]) -> dict[str, Any]:
    rows = []
    for rollout_dir in rollout_dirs:
        try:
            report = analyse(config, rollout_dir)[0]
            rows.append({k: report[k] for k in ("rollout", "harness", "status", "reason", "exportable")}
                        | {"n_infra_failed_calls": report["calls"]["n_infra_failed"], "issues": report["issues"]})
        except (OSError, ValueError, KeyError) as exc:
            rows.append({"rollout": rollout_dir.name, "status": "unreadable", "reason": str(exc), "exportable": False})
    by_status: dict[str, int] = {}
    attempts: dict[str, list[str]] = {}
    for rollout_dir, row in zip(rollout_dirs, rows):
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
        attempts.setdefault(_base(rollout_dir), []).append(row["status"])
    return {
        "n_rollouts": len(rows),
        "by_status": by_status,
        "n_exportable": sum(bool(r["exportable"]) for r in rows),
        "attempts": {base: {"n_runs": len(s), "n_infra": s.count(INFRA_ERROR),
                            "n_agent_failures": s.count(TIMEOUT) + s.count(CLI_FAILED), "statuses": s}
                     for base, s in attempts.items()},
        "rollouts": rows,
    }
