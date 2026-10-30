"""Acceptance: grades against the rubric, pass/fail, and the export of training data.

A judge returns a score and a reason per rubric criterion (0..max_score); with several judges
each criterion takes the median. An attempt passes when sum(score) / sum(max_score) reaches
``grading.pass_ratio``. Export keeps the trainable segments of attempts that passed and are
clean, drops segments longer than ``export.max_tokens`` and writes stats for the next feedback.
"""

from __future__ import annotations

import json
import logging
import statistics
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trajevo.config import Config, ExportConfig
from trajevo.fsutil import read_json, write_json, write_jsonl
from trajevo.generate import RUBRIC, Rubric, check_rubric, file_problems, load_spec
from trajevo.trajectory import INFRA_ERROR, MAIN, TRAINABLE_KINDS, Segment, analyse

if TYPE_CHECKING:
    from trajevo.pipeline import Layout

# --- grades ----------------------------------------------------------------------------------------


class _File(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class Score(_File):
    id: str
    score: float = Field(ge=0)
    reason: str = ""


class Grade(_File):
    scores: list[Score]
    notes: str = ""

    @model_validator(mode="after")
    def _unique(self) -> Grade:
        ids = [s.id for s in self.scores]
        if len(ids) != len(set(ids)):
            raise ValueError("each rubric item must be scored exactly once")
        return self


class Outcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    ratio: float
    passed: bool
    scores: dict[str, float]
    weak_items: tuple[str, ...] = ()  # items scored below half of their range


def check_grade(path: Path, rubric_path: Path) -> list[str]:
    problems = file_problems(path, Grade) or check_rubric(rubric_path)
    if problems:
        return problems
    rubric = Rubric.model_validate(read_json(rubric_path))
    grade = Grade.model_validate(read_json(path))
    given = {s.id: s.score for s in grade.scores}
    out = []
    missing = [i.id for i in rubric.items if i.id not in given]
    if missing:
        out.append(f"{path.name} does not score {missing}")
    extra = sorted(set(given) - {i.id for i in rubric.items})
    if extra:
        out.append(f"{path.name} scores unknown items {extra}")
    over = [i.id for i in rubric.items if given.get(i.id, 0) > i.max_score]
    if over:
        out.append(f"{path.name} scores above max_score for {over}")
    return out


def outcome(rubric: Rubric, grades: list[Grade], pass_ratio: float) -> Outcome:
    if not grades:
        raise ValueError("need at least one grade")
    scores: dict[str, float] = {}
    for item in rubric.items:
        given = [s.score for g in grades for s in g.scores if s.id == item.id]
        scores[item.id] = min(float(statistics.median(given)), float(item.max_score)) if given else 0.0
    ratio = round(sum(scores.values()) / rubric.max_total, 4)
    weak = tuple(i.id for i in rubric.items if scores[i.id] < i.max_score / 2)
    return Outcome(ratio=ratio, passed=ratio >= pass_ratio, scores=scores, weak_items=weak)


def outcome_from_files(rubric_path: Path, grade_paths: list[Path], pass_ratio: float) -> tuple[Outcome | None, list[str]]:
    problems = [p for g in grade_paths for p in check_grade(g, rubric_path)]
    if not grade_paths:
        problems.append("no grades")
    if problems:
        return None, problems
    rubric = Rubric.model_validate(read_json(rubric_path))
    return outcome(rubric, [Grade.model_validate(read_json(g)) for g in grade_paths], pass_ratio), []


# --- token counting -------------------------------------------------------------------------------

log = logging.getLogger(__name__)

Counter = Callable[[list[dict[str, Any]], list[dict[str, Any]] | None], int]


def _estimator(chars_per_token: float) -> Counter:
    """ASCII text at ``chars_per_token``; other characters (CJK etc.) count about one token each."""

    def count(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
        text = json.dumps(messages, ensure_ascii=False) + json.dumps(tools or [], ensure_ascii=False)
        wide = sum(1 for ch in text if ord(ch) > 0x2E7F)
        return int((len(text) - wide) / chars_per_token) + wide + 1

    return count


def _hf_counter(name: str) -> Counter:
    try:
        from transformers import AutoTokenizer  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError("export.tokenizer is set but `transformers` is not installed") from exc
    tokenizer = AutoTokenizer.from_pretrained(name)  # never trust_remote_code: no code from the repo runs

    def count(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
        ids = tokenizer.apply_chat_template(messages, tools=tools, tokenize=True)
        return len(ids)

    return count


def make_counter(cfg: ExportConfig) -> Counter | None:
    """None when no length limit is configured."""
    if cfg.max_tokens is None:
        return None
    if cfg.tokenizer:
        return _hf_counter(cfg.tokenizer)
    log.warning("export.max_tokens without export.tokenizer: lengths are estimated (%.1f chars/token)",
                cfg.chars_per_token)
    return _estimator(cfg.chars_per_token)


# --- export -----------------------------------------------------------------------------------------

OUTCOME = "outcome.json"


def _outcomes(lay: Layout, task_id: str) -> list[tuple[Path, dict[str, Any]]]:
    out = []
    for attempt_dir in sorted(p for p in lay.attempts(task_id).glob("*") if p.is_dir()):
        try:
            outcome = read_json(attempt_dir / OUTCOME)
        except (OSError, json.JSONDecodeError):
            continue
        if not outcome.get("superseded"):
            out.append((attempt_dir, outcome))
    return out


def _segment_record(segment: Segment, meta: dict[str, Any]) -> dict[str, Any]:
    return {"messages": list(segment.messages), "tools": list(segment.tools) or None,
            "meta": {**meta, "segment": segment.index, "chain_type": segment.kind, "compacted": segment.compacted}}


def _fits(counter: Counter | None, limit: int | None, record: dict[str, Any], dropped: dict[str, int]) -> bool:
    if counter is None or limit is None:
        return True
    try:
        n = counter(record["messages"], record["tools"])
    except Exception as exc:  # noqa: BLE001 - a chat template that rejects a record drops only it
        log.warning("cannot count tokens: %s", exc)
        dropped["uncountable"] = dropped.get("uncountable", 0) + 1
        return False
    record["meta"]["n_tokens"] = n
    if n > limit:
        dropped["too_long"] = dropped.get("too_long", 0) + 1
        return False
    return True


def _task_stats(lay: Layout, item: dict[str, Any], graded: list[dict[str, Any]]) -> dict[str, Any]:
    task_id = item["id"]
    build = lay.work(task_id) / "build.json"
    built = build.exists() and read_json(build).get("ok", False)
    stats: dict[str, Any] = {"id": task_id, "scenario_id": item.get("scenario_id"), "mode": item.get("mode"),
                             "situation": item.get("situation"), "built": built}
    if not built:
        stats["build_problems"] = read_json(build).get("problems", [])[:5] if build.exists() else ["not built"]
        return stats
    used = read_json(build).get("materials") or []
    stats["real_files"] = sorted({name for u in used for name in u.get("matched", [])})
    stats["materials_used"] = [{"file": u["file"], "use": u["use"]} for u in used if u.get("ok")]
    ratios = [o.get("ratio", 0.0) for o in graded]
    passed = sum(bool(o.get("passed")) for o in graded)
    weak: dict[str, int] = {}
    for o in graded:
        for item_id in o.get("weak_items") or []:
            weak[item_id] = weak.get(item_id, 0) + 1
    try:
        criteria = {c["id"]: c["criterion"] for c in read_json(lay.task(task_id) / RUBRIC)["items"]}
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        criteria = {}
    stats.update({
        "n_attempts": len(graded),
        "n_passed": passed,
        "pass_rate": round(passed / len(graded), 4) if graded else None,
        "mean_ratio": round(sum(ratios) / len(ratios), 4) if ratios else None,
        "weak_items": [{"id": k, "n_attempts": v, "criterion": criteria.get(k, "")}
                       for k, v in sorted(weak.items(), key=lambda kv: -kv[1])],
        "flag": ("too_easy" if graded and passed == len(graded) else "unsolved" if graded and not passed else None),
    })
    return stats


def _scenario_stats(scenarios: list[dict[str, Any]], tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for scenario in scenarios:
        mine = [t for t in tasks if t.get("scenario_id") == scenario["id"]]
        attempts = sum(t.get("n_attempts") or 0 for t in mine)
        passed = sum(t.get("n_passed") or 0 for t in mine)
        out.append({"id": scenario["id"], "domain": scenario.get("domain"), "capability": scenario.get("capability"),
                    "mode": scenario.get("mode"), "with_skills": scenario.get("with_skills"),
                    "with_mcp": scenario.get("with_mcp"), "substrate": scenario.get("substrate"),
                    "modality": scenario.get("modality"),
                    "n_tasks": len(mine), "n_built": sum(bool(t["built"]) for t in mine),
                    "real_files": sum(len(t.get("real_files") or []) for t in mine),
                    "pass_rate": round(passed / attempts, 4) if attempts else None})
    return out


class _Collector:
    """SFT records and preference pairs of one export."""

    def __init__(self, config: Config, iteration: int) -> None:
        self.config, self.iteration = config, iteration
        self.counter = make_counter(config.export)
        self.sft: list[dict[str, Any]] = []
        self.pairs: list[dict[str, Any]] = []
        self.dropped: dict[str, int] = {}

    def add_task(self, task_dir: Path, outcomes: list[tuple[Path, dict[str, Any]]], task_id: str | None = None,
                 extra: dict[str, Any] | None = None) -> None:
        spec = load_spec(task_dir)
        task_id = task_id or task_dir.name
        chosen, rejected = [], []
        for attempt_dir, outcome in outcomes:
            if outcome.get("status") == INFRA_ERROR:
                continue
            report, segments = analyse(task_dir, spec, attempt_dir / "out", self.config.export)
            meta = {"iter": self.iteration, "task_id": task_id, "scenario_id": spec.scenario_id,
                    "attempt": attempt_dir.name, "mode": spec.mode, "ratio": outcome.get("ratio"),
                    "turns": report["turns"], **(extra or {})}
            main = next((s for s in segments if s.kind == MAIN), None)
            if outcome.get("passed") and report["clean"]:
                for segment in (s for s in segments if s.kind in TRAINABLE_KINDS):
                    record = _segment_record(segment, meta)
                    if _fits(self.counter, self.config.export.max_tokens, record, self.dropped):
                        self.sft.append(record)
                if main is not None:
                    chosen.append((outcome, main, meta))
            elif outcome.get("passed"):
                self.dropped["passed_not_clean"] = self.dropped.get("passed_not_clean", 0) + 1
            elif main is not None and outcome.get("graded") is not False:
                rejected.append((outcome, main, meta))
        if self.config.export.pairs:
            self._pair(task_id, chosen, rejected)

    def _pair(self, task_id: str, chosen: list, rejected: list) -> None:
        chosen.sort(key=lambda c: -c[0].get("ratio", 0))
        rejected.sort(key=lambda r: r[0].get("ratio", 0))
        for (_, good, gmeta), (_, bad, bmeta) in list(zip(chosen, rejected))[:self.config.export.max_pairs_per_task]:
            self.pairs.append({"chosen": {"messages": list(good.messages), "tools": list(good.tools) or None},
                               "rejected": {"messages": list(bad.messages), "tools": list(bad.tools) or None},
                               "meta": {"iter": self.iteration, "task_id": task_id, "chosen": gmeta["attempt"],
                                        "rejected": bmeta["attempt"], "chosen_ratio": gmeta["ratio"],
                                        "rejected_ratio": bmeta["ratio"]}})


def run_export(config: Config, lay: Layout, iteration: int) -> dict[str, Any]:
    collector = _Collector(config, iteration)
    tasks: list[dict[str, Any]] = []
    for item in lay.items():
        task_dir = lay.task(item["id"])
        outcomes = _outcomes(lay, item["id"]) if task_dir.is_dir() else []
        # infra failures and attempts the judges could not grade say nothing about the task
        graded = [o for _, o in outcomes if o.get("status") != INFRA_ERROR and o.get("graded") is not False]
        tasks.append(_task_stats(lay, item, graded))
        if outcomes:
            collector.add_task(task_dir, outcomes)
    write_jsonl(lay.export / "sft.jsonl", collector.sft)
    if config.export.pairs:
        write_jsonl(lay.export / "pairs.jsonl", collector.pairs)
    built = [t for t in tasks if t["built"]]
    stats = {"iteration": iteration, "pass_ratio": config.grading.pass_ratio,
             "scenarios": _scenario_stats(lay.scenarios(), tasks), "tasks": tasks}
    write_json(lay.export / "stats.json", stats)
    summary = {
        "iteration": iteration,
        "n_scenarios": len(stats["scenarios"]),
        "n_tasks": len(tasks),
        "n_built": len(built),
        "n_attempts": sum(t.get("n_attempts") or 0 for t in built),
        "n_passed": sum(t.get("n_passed") or 0 for t in built),
        "n_sft": len(collector.sft),
        "n_pairs": len(collector.pairs),
        "dropped": collector.dropped,
        "flags": {f: sum(t.get("flag") == f for t in built) for f in ("too_easy", "unsolved")},
    }
    write_json(lay.export / "summary.json", summary)
    return summary
