"""Export clean, strictly successful gateway trajectories."""
from __future__ import annotations
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from trajevo.config import Config, ExportConfig
from trajevo.tasks import load_spec
from trajevo.fsutil import read_json
from trajevo.trajectory import INFRA_ERROR, MAIN, TRAINABLE_KINDS, Segment, analyse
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


OUTCOME = "outcome.json"


def attempt_outcomes(attempts: Path) -> list[tuple[Path, dict[str, Any]]]:
    outcomes = []
    for attempt in sorted(p for p in attempts.glob("*") if p.is_dir()):
        try:
            outcome = read_json(attempt / OUTCOME)
        except (OSError, json.JSONDecodeError):
            continue
        if not outcome.get("superseded"):
            outcomes.append((attempt, outcome))
    return outcomes


def count_task_trajectories(config: Config, task: Path, attempts: Path) -> int:
    """Use the same cleanliness and length filters as the final SFT exporter."""
    collector = _Collector(config, 0)
    collector.add_task(task, attempt_outcomes(attempts))
    return len(collector.sft)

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
            meta = {"iter": self.iteration, "task_id": task_id,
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
