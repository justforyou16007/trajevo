"""``trajevo export``: SFT JSONL + preference pairs, behind an evidence gate.

Curate decides which rollouts are candidates (``curate/selection.json``); export re-verifies
every candidate from the files on disk before it can become training data:

1. the task passes ``check task``; its leakage record is passing and current for the task's
   content and for the configured benchmark index and settings; its review verdict
   (``validation.output``) is ``ok`` and came from the one successful ``validation.role``
   session whose inputs are the task's current files; and (``validation.require_strong_pass``)
   some rollout of a strong harness passed it, recomputed from provenanced grades
2. the rollout ran on exactly this version of the task (task digest recorded at open)
3. the trace, recomputed from the raw logs, is ``ok`` with no issues
4. what the student was sent: turn 1 is exactly the task's instruction.md; a task without a
   simulated user has exactly one turn; in a conversation every later user message is
   exactly a simulated-user reply, in order, every student reply the simulated user saw is
   exactly what the student answered, and the simulated user ended the dialogue
5. exactly ``grading.n_judges`` grades, each produced by the one successful session of role
   ``grading.judge_role`` in its directory, whose recorded inputs are this rollout's final
   workspace and transcript and the task's rubric and instruction; pass/fail is recomputed
   from those grades: ``chosen`` must pass, ``rejected`` (losing side of a pair) must not

Anything missing or failing is refused and listed with its reasons in the summary. The pool
(all iterations' SFT records) only takes iterations exported against the current benchmark
index; older ones are listed as stale until they are exported again.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from trajevo.check import check_selection, check_task, check_validation, outcome_from_files
from trajevo.config import Config
from trajevo.leakage import current_digest, record_problem
from trajevo.schemas import Outcome, Selection, SelectionItem, SftRecord
from trajevo.storage import (
    RunLayout,
    file_digest,
    file_lock,
    iter_jsonl,
    normalize_text,
    read_json,
    task_digest,
    text_digest,
    tree_digest,
    write_json,
    write_jsonl,
)
from trajevo.token_count import Counter, make_counter
from trajevo.trace import DIALOGUE_FILE, analyse
from trajevo.trajectory import MAIN, TRAINABLE_KINDS, Segment, render_transcript

log = logging.getLogger(__name__)


class ExportError(RuntimeError):
    pass


def _inside(child: Path, parent: Path) -> bool:
    child, parent = child.resolve(), parent.resolve()
    return child == parent or parent in child.parents


def _the_session(directory: Path, role: str) -> tuple[dict[str, Any] | None, str]:
    """The one successful spawn session of ``role`` in ``directory`` (else None and why). A
    session that timed out or exited with an error is not successful, even if it left a
    valid-looking product behind."""
    records = [read_json(p) for p in sorted((directory / ".trajevo").glob("*.spawn.json"))]
    ok = [r for r in records if r.get("ok") and not r.get("timed_out") and r.get("returncode") == 0]
    if len(ok) != 1 or ok[0].get("role") != role:
        return None, f"expected exactly one successful {role!r} session, found {[(r.get('role'), r.get('attempt')) for r in ok]}"
    return ok[0], ""


def _input_mismatch(record: dict[str, Any], expected: dict[str, str]) -> list[str]:
    inputs = record.get("inputs") or {}
    return sorted(name for name, digest in expected.items() if inputs.get(name) != digest)


Judges = frozenset[tuple[str, str, str]] | None  # judges the audit covered; None = no audit
JUDGE_INPUTS = ("workspace", "transcript.md", "rubric.json", "instruction.md")


def judge_identity(record: dict[str, Any]) -> tuple[str, str, str]:
    """What makes a judge the same judge: endpoint, model and the exact prompt."""
    return str(record.get("endpoint")), str(record.get("model")), str(record.get("prompt_sha256"))


def grade_provenance(config: Config, task_dir: Path, rollout_dir: Path, grade: Path, judges: Judges = None) -> str | None:
    """None if the one successful judge session in the grade's directory produced ``grade``
    from this rollout and task (and, with an audit, ran on a judge the audit covered)."""
    label = f"{grade.parent.name}/grade.json"
    record, why = _the_session(grade.parent, config.grading.judge_role)
    if record is None:
        return f"{label}: {why} in its directory"
    if set(record.get("inputs") or {}) != set(JUDGE_INPUTS):
        return f"{label}: a judge gets exactly {list(JUDGE_INPUTS)}, this one got {sorted(record.get('inputs') or {})}"
    wrong = _input_mismatch(record, {
        "workspace": tree_digest(rollout_dir / "workspace"),
        "transcript.md": file_digest(rollout_dir / "transcript.md"),
        "rubric.json": file_digest(task_dir / "rubric.json"),
        "instruction.md": file_digest(task_dir / "instruction.md"),
    })
    if wrong:
        return f"{label}: the judge's inputs {wrong} are not this rollout's / task's"
    if (record.get("outputs") or {}).get("grade.json") != file_digest(grade):
        return f"{label} is not the file the judge session produced"
    if judges is not None and judge_identity(record) not in judges:
        endpoint, model, prompt = judge_identity(record)
        return (f"{label}: graded by ({endpoint}, {model}, prompt {prompt[:12]}), a judge the audit did not cover "
                f"(use the same judge role and prompt file for anchors and rollouts)")
    return None


def validation_provenance(config: Config, task_dir: Path) -> str | None:
    """None if the task's review verdict is ``ok`` and was produced by the one successful
    validator session, whose inputs are the task's current files; else why not."""
    path = task_dir / config.validation.output
    label = config.validation.output
    if not path.is_file():
        return f"{label} is missing (the task was not reviewed)"
    record, why = _the_session(path.parent, config.validation.role)
    if record is None:
        return f"{label}: {why} (to review again, delete {path.parent.name}/ entirely first)"
    expected = {
        "workspace": tree_digest(task_dir / "workspace"),
        "rubric.json": file_digest(task_dir / "rubric.json"),
        "instruction.md": file_digest(task_dir / "instruction.md"),
    }
    if (task_dir / "user_sim.md").exists():
        expected["user_sim.md"] = file_digest(task_dir / "user_sim.md")
    wrong = _input_mismatch(record, expected)
    if wrong:
        return f"{label}: the review saw other versions of {wrong} (the task changed after review; " \
               f"delete {path.parent.name}/ and review again)"
    if (record.get("outputs") or {}).get(path.name) != file_digest(path):
        return f"{label} is not the file the validator session produced"
    problems = check_validation(path)
    if problems:
        return f"{label}: {problems}"
    if not read_json(path).get("ok"):
        return f"{label}: the review rejected the task"
    return None


def graded_outcome(config: Config, task_dir: Path, rollout_dir: Path, judges: Judges = None
                   ) -> tuple[Outcome | None, list[str]]:
    """Pass/fail of a rollout, recomputed from exactly ``grading.n_judges`` provenanced grades."""
    grades = sorted((rollout_dir / "grades").glob("*/grade.json"))
    problems = []
    if len(grades) != config.grading.n_judges:
        problems.append(f"{len(grades)} grade(s), expected exactly grading.n_judges={config.grading.n_judges}")
    problems.extend(p for g in grades if (p := grade_provenance(config, task_dir, rollout_dir, g, judges)))
    outcome, grade_problems = outcome_from_files(task_dir / "rubric.json", grades, config.grading.pass_threshold)
    problems.extend(f"grades: {p}" for p in grade_problems)
    return outcome, problems


def attempt_problems(config: Config, task_dir: Path, rollout_dir: Path
                     ) -> tuple[dict[str, Any], list[Segment], list[str]]:
    """(trace report, segments, problems) of one attempt: it ran on the task's current version,
    was sent exactly what its sources allow, and its transcript is the one its logs render."""
    report, segments = analyse(config, rollout_dir)
    problems = []
    if report["task_sha256"] != task_digest(task_dir):
        problems.append("the rollout did not run on the current version of the task")
    session_path = rollout_dir / "session.json"
    if not session_path.exists():
        return report, segments, [*problems, "no session.json"]
    conversation = (task_dir / "user_sim.md").exists()
    problems.extend(_turn_problems(task_dir, rollout_dir, read_json(session_path), report, conversation))
    problems.extend(_transcript_problems(rollout_dir, segments))
    return report, segments, problems


def strong_pass_problem(config: Config, task_dir: Path, judges: Judges = None) -> str | None:
    """None if some rollout of a strong harness passed the task's current version, as a
    clean attempt (same checks as an exported rollout, minus trace issues that do not make a
    pass doubtful) with provenanced grades; else why not, attempt by attempt."""
    harnesses = set(config.validation.strong_harnesses)
    why: list[str] = []
    for rollout_dir in sorted(p for p in (task_dir / "rollouts").glob("*") if p.is_dir()):
        try:
            session = rollout_dir / "session.json"
            if not session.exists() or read_json(session).get("harness") not in harnesses:
                continue
            report, _, problems = attempt_problems(config, task_dir, rollout_dir)
            if report["status"] == "infra_error":
                problems.append(f"trace status infra_error ({report['reason']})")
            outcome, grade_problems = graded_outcome(config, task_dir, rollout_dir, judges)
            problems.extend(grade_problems)
            if outcome is not None and not outcome.passed:
                problems.append(f"did not pass (score {outcome.score})")
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:  # one bad attempt must not hide another
            problems = [f"unreadable evidence: {type(exc).__name__}: {exc}"]
        if not problems:
            return None
        why.append(f"{rollout_dir.name}: {problems[0]}")
    detail = "; ".join(why) if why else "no attempt found"
    return f"no rollout of {sorted(harnesses)} passed this version of the task ({detail})"


def task_problems(config: Config, task_dir: Path, index_digest: str, judges: Judges = None) -> list[str]:
    """Everything a task must satisfy before any of its rollouts is exported."""
    problems = list(check_task(task_dir, config.harness_files, config.build, config.corpus.dir))
    leak = record_problem(task_dir, index_digest)
    if leak:
        problems.append(leak)
    review = validation_provenance(config, task_dir)
    if review:
        problems.append(review)
    if config.validation.require_strong_pass:
        strong = strong_pass_problem(config, task_dir, judges)
        if strong:
            problems.append(strong)
    return problems


def _turn_problems(task_dir: Path, rollout_dir: Path, session: dict[str, Any], report: dict[str, Any],
                   conversation: bool) -> list[str]:
    """What the student was sent and what the simulated user saw, against their sources."""
    turns = session.get("turns") or []
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
    if not turns or turns[0].get("prompt_sha256") != text_digest(instruction):
        return ["the first turn did not send the task's instruction.md"]
    if not conversation:
        return [] if len(turns) == 1 else [f"a task without a simulated user had {len(turns)} turns"]
    if not report["dialogue"]["done"]:
        return ["conversation task without a finished dialogue"]
    dialogue = list(iter_jsonl(rollout_dir / DIALOGUE_FILE))
    spoken = [t for t in dialogue if t.get("role") in ("user", "assistant")]
    problems = []
    if not spoken or spoken[0].get("source") != "instruction" or \
            normalize_text(spoken[0].get("content") or "") != normalize_text(instruction):
        problems.append("dialogue.jsonl does not start with the task's instruction.md")
    sim_messages = [t["content"] for t in spoken if t.get("role") == "user" and t.get("source") == "sim"]
    if [t.get("prompt_sha256") for t in turns[1:]] != [text_digest(m) for m in sim_messages]:
        problems.append("the user turns sent to the student are not exactly the simulated user's replies")
    replies = [t["content"] for t in spoken if t.get("role") == "assistant"]
    if [normalize_text(r) for r in replies] != [normalize_text(t.get("result") or "") for t in turns]:
        problems.append("the replies the simulated user saw are not exactly the student's answers")
    return problems


def _task_verdict(config: Config, task_dir: Path, index_digest: str, cache: dict[Path, list[str]],
                  judges: Judges) -> list[str]:
    key = task_dir.resolve()
    if key not in cache:
        try:
            cache[key] = task_problems(config, task_dir, index_digest, judges)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            cache[key] = [f"unreadable evidence: {type(exc).__name__}: {exc}"]
    return cache[key]


def verify(config: Config, iter_dir: Path, item: SelectionItem, index_digest: str,
           task_cache: dict[Path, list[str]] | None = None, judges: Judges = None
           ) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    """(segments, evidence, problems) for one selected rollout. ``task_cache`` keeps the
    task-level verdict across the items of one export (several rollouts per task)."""
    task_dir, rollout_dir = iter_dir / item.task_dir, iter_dir / item.rollout_dir
    if not _inside(rollout_dir, task_dir / "rollouts"):
        return [], {}, [f"{item.rollout_dir} is not a rollout of {item.task_dir}"]
    problems = [f"task: {p}" for p in _task_verdict(config, task_dir, index_digest,
                                                     task_cache if task_cache is not None else {}, judges)]
    report, segments, attempt = attempt_problems(config, task_dir, rollout_dir)
    if not report["exportable"]:
        problems.append(f"trace: status={report['status']} {report['reason']} issues={report['issues']}")
    problems.extend(attempt)
    if report["harness"] != item.source:
        problems.append(f"source {item.source!r} does not match the session's harness {report['harness']!r}")
    outcome, grade_problems = graded_outcome(config, task_dir, rollout_dir, judges)
    problems.extend(grade_problems)
    if outcome is not None:
        if item.role == "chosen" and not outcome.passed:
            problems.append(f"chosen rollout did not pass (score {outcome.score}, failed {list(outcome.failed_items)})")
        if item.role == "rejected" and outcome.passed:
            problems.append("rejected rollout actually passed")
    evidence = {"score": outcome.score if outcome else None, "n_judges": config.grading.n_judges, "trace": report}
    return [asdict(s) for s in segments], evidence, problems


def _transcript_problems(rollout_dir: Path, segments: list[Segment]) -> list[str]:
    """The transcript the judges saw must be the one rendered from this rollout's logs."""
    path = rollout_dir / "transcript.md"
    if not path.exists():
        return ["transcript.md is missing (run `trajevo trace`)"]
    if path.read_bytes() != render_transcript(segments).encode("utf-8"):
        return ["transcript.md does not match the rollout's logs (re-run `trajevo trace` and re-grade)"]
    return []


def _task_meta(task_dir: Path) -> dict[str, Any]:
    """What a record says about its task: category, direction kind / lineage, initial-state base."""
    direction = read_json(task_dir / "direction.json") if (task_dir / "direction.json").exists() else {}
    blueprint = read_json(task_dir / "blueprint.json") if (task_dir / "blueprint.json").exists() else {}
    return {"category": direction.get("category"), "direction_kind": direction.get("kind", "new_capability"),
            "derived_from": direction.get("derived_from"), "initial_state_of": blueprint.get("initial_state_of")}


def _records(
    item: SelectionItem, segments: list[dict[str, Any]], score: float | None, iteration: int, iter_dir: Path,
    counter: Counter | None, max_tokens: int | None, dropped: dict[str, int], shares: list[float],
) -> list[SftRecord]:
    records = []
    for segment in segments:
        if segment["kind"] not in TRAINABLE_KINDS:
            continue
        messages, tools = list(segment["messages"]), list(segment["tools"]) or None
        try:
            n_tokens = counter(messages, tools) if counter else None
        except Exception as exc:  # noqa: BLE001 - a chat template that rejects a record drops only it
            log.warning("cannot count tokens of %s segment %s: %s", item.rollout_dir, segment["index"], exc)
            dropped["uncountable"] = dropped.get("uncountable", 0) + 1
            continue
        if n_tokens is not None and max_tokens is not None and n_tokens > max_tokens:
            dropped["too_long"] = dropped.get("too_long", 0) + 1
            continue
        if counter and n_tokens:
            try:
                fixed = counter([m for m in messages if m.get("role") == "system"], tools)
                shares.append(fixed / n_tokens)
            except Exception:  # noqa: BLE001 - e.g. templates that require a user turn; share is informational
                pass
        records.append(SftRecord(
            messages=messages,
            tools=tools,
            meta={
                "iter": iteration,
                "task_id": Path(item.task_dir).name,
                "rollout": item.rollout_dir,
                "source": item.source,
                "score": score,
                **_task_meta(iter_dir / item.task_dir),
                "chain_type": segment["kind"],
                "segment_idx": segment["index"],
                "compacted": segment["compacted"],
                "n_tokens": n_tokens,
            },
        ))
    return records


def _single_main(segments: list[dict[str, Any]], counter: Counter | None, max_tokens: int | None
                 ) -> dict[str, Any] | None:
    """Pairs are only built from simple rollouts: exactly one trainable segment, the main one,
    within the training window."""
    trainable = [s for s in segments if s["kind"] in TRAINABLE_KINDS]
    if len(trainable) != 1 or trainable[0]["kind"] != MAIN:
        return None
    main = trainable[0]
    if counter is not None and max_tokens is not None:
        try:
            if counter(list(main["messages"]), list(main["tools"]) or None) > max_tokens:
                return None
        except Exception:  # noqa: BLE001 - uncountable: not used, like in the SFT records
            return None
    return main


def rebuild_pool(config: Config, index_digest: str) -> tuple[int, list[str]]:
    """(pool size, stale iterations): only exports made against the current benchmark index.
    Locked: several exports (iterations) may rebuild it at the same time."""
    pool = config.require_pool_path()
    with file_lock(pool.with_name(pool.name + ".lock"), wait_s=600, stale_s=3600):
        return _rebuild_pool(config, index_digest)


def _rebuild_pool(config: Config, index_digest: str) -> tuple[int, list[str]]:
    current, stale = [], []
    for summary in sorted(config.require_run_root().glob("iter_*/export/summary.json")):
        exported = read_json(summary).get("index_sha256")
        (current if exported == index_digest else stale).append(summary.parent)

    def rows():
        for export_dir in current:
            yield from iter_jsonl(export_dir / "sft.jsonl")

    return write_jsonl(config.require_pool_path(), rows()), [d.parent.name for d in stale]


def run_export(config: Config, iteration: int) -> dict[str, Any]:
    config.require_pool_path()  # fail before any work, not after
    layout = RunLayout(config.require_run_root(), iteration)
    problems = check_selection(layout.selection, layout.iter_dir)
    if problems:
        raise ExportError(f"selection: {problems}")
    config.require_compaction_markers()
    selection = Selection.model_validate(read_json(layout.selection))
    index_digest = current_digest(config)  # once: it hashes every benchmark text
    from trajevo.audit import export_verdict

    audit_problem, audit_status, judges = export_verdict(config, iteration)
    counter = make_counter(config.export)
    dropped: dict[str, int] = {}
    shares: list[float] = []
    records: list[SftRecord] = []
    refused: list[dict[str, Any]] = []
    task_cache: dict[Path, list[str]] = {}
    chosen_main: dict[str, list[tuple[SelectionItem, dict[str, Any]]]] = {}
    rejected_main: dict[str, list[tuple[SelectionItem, dict[str, Any]]]] = {}
    for item in selection.items:
        try:
            segments, evidence, item_problems = verify(config, layout.iter_dir, item, index_digest, task_cache, judges)
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            segments, evidence, item_problems = [], {}, [f"unreadable evidence: {type(exc).__name__}: {exc}"]
        if audit_problem:
            item_problems = [*item_problems, audit_problem]
        if item_problems:
            refused.append({"rollout": item.rollout_dir, "role": item.role, "problems": item_problems})
            continue
        main = _single_main(segments, counter, config.export.max_tokens)
        bucket = chosen_main if item.role == "chosen" else rejected_main
        if main is not None:
            bucket.setdefault(item.task_dir, []).append((item, main))
        if item.role == "chosen":
            records.extend(_records(item, segments, evidence["score"], iteration, layout.iter_dir,
                                    counter, config.export.max_tokens, dropped, shares))
    pairs = []
    for task, losers in rejected_main.items():
        winners = chosen_main.get(task) or []
        if not winners:
            continue
        for n, (loser, loser_seg) in enumerate(losers[: config.export.max_pairs_per_task]):
            winner, winner_seg = winners[n % len(winners)]
            pairs.append({
                "task_id": Path(task).name,
                "tools": winner_seg["tools"],
                "chosen": {"rollout": winner.rollout_dir, "source": winner.source, "messages": winner_seg["messages"]},
                "rejected": {"rollout": loser.rollout_dir, "source": loser.source, "messages": loser_seg["messages"]},
            })
    n_sft = write_jsonl(layout.export_dir / "sft.jsonl", (r.model_dump() for r in records))
    n_pairs = write_jsonl(layout.export_dir / "pairs.jsonl", pairs)
    summary: dict[str, Any] = {
        "index_sha256": index_digest,
        "judge_audit": audit_status,
        "n_selected": len(selection.items),
        "n_refused": len(refused),
        "refused": refused,
        "n_sft_records": n_sft,
        "n_pairs": n_pairs,
        "dropped_segments": dropped,
        "mean_system_tools_token_share": round(sum(shares) / len(shares), 4) if shares else None,
        "sft_path": str(layout.export_dir / "sft.jsonl"),
    }
    write_json(layout.export_dir / "summary.json", summary)
    pool_size, stale = rebuild_pool(config, index_digest)
    summary = {**summary, "pool_size": pool_size, "stale_iterations": stale}
    write_json(layout.export_dir / "summary.json", summary)
    return summary
