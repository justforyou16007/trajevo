from __future__ import annotations

import json
from pathlib import Path

import pytest

from trajevo.leakage import LeakageIndex, containment, shingles
from trajevo.loop import error_ratio
from trajevo.schemas import Direction
from trajevo.stages.common import safe_id
from trajevo.stages.curate import ROUTE_KEEP_EASY, ROUTE_STRONG, ROUTE_STUDENT, ROUTE_TOO_EASY, route_task
from trajevo.stages.design import allocate
from trajevo.storage import RunLayout, write_json, write_jsonl
from trajevo.token_count import make_counter
from trajevo.config import ExportConfig

EVAL_TEXT = "Migrate the inventory service config to schema v2 and write a short report of what changed"


def test_containment_survives_padding() -> None:
    index = LeakageIndex.build([("heldout/a", EVAL_TEXT)], 8)
    padding = " ".join(f"filler sentence {i} about cooking pasta." for i in range(300))
    assert index.closest(f"{padding} {EVAL_TEXT.upper()}! {padding}")[0] == 1.0
    assert index.closest(f"{padding}")[0] == 0.0
    assert index.closest("Migrate the payroll service config to schema v3 and email the team")[0] < 0.3


def test_short_eval_text_is_too_generic_to_judge() -> None:
    index = LeakageIndex.build([("diagnostic/short", "Fix the failing tests")], 8)
    assert index.closest("Please fix the failing tests in the parser module")[0] == 0.0
    assert containment(frozenset(), shingles("x", 8)) == 0.0


def test_shared_files(tmp_path: Path) -> None:
    eval_task = tmp_path / "eval" / "t1"
    (eval_task / "workspace").mkdir(parents=True)
    (eval_task / "instruction.md").write_text(EVAL_TEXT, encoding="utf-8")
    big = "row," * 200
    (eval_task / "workspace" / "data.csv").write_text(big, encoding="utf-8")
    (eval_task / "workspace" / "tiny.txt").write_text("hi", encoding="utf-8")
    index = LeakageIndex.from_task_dirs([("heldout/t1", eval_task)], 8, 256)
    mine = tmp_path / "mine"
    (mine / "sub").mkdir(parents=True)
    (mine / "sub" / "copy.csv").write_bytes((big + "  \r\n").encode())  # CRLF + trailing spaces
    (mine / "tiny.txt").write_text("hi", encoding="utf-8")
    assert index.shared_files(mine) == ["sub/copy.csv == heldout/t1/data.csv"]


def test_safe_id_never_collides_silently() -> None:
    assert safe_id("plain-id") == "plain-id"
    assert safe_id("a b") != safe_id("a.b")
    long_a, long_b = "x" * 60 + "a", "x" * 60 + "b"
    assert safe_id(long_a) != safe_id(long_b) and len(safe_id(long_a)) <= 48


def test_allocate_respects_priority_and_budget() -> None:
    dirs = [
        Direction(id="low", category="c", description="d", priority=1, target_tasks=5),
        Direction(id="high", category="c", description="d", priority=5, target_tasks=3),
        Direction(id="mid", category="c", description="d", priority=3, target_tasks=3),
    ]
    assert [(d.id, n) for d, n in allocate(dirs, 5)] == [("high", 3), ("mid", 2)]


def _attempt(task: Path, name: str, passed: bool, status: str = "ok", score: float | None = None,
             exportable: bool = True) -> None:
    d = task / "rollouts" / name
    write_json(d / "rollout.json", {"status": status, "exportable": exportable, "stats": {"n_compactions": 0}})
    write_json(d / "outcome.json", {"score": score if score is not None else float(passed), "passed": passed})


def test_route_task(tmp_path: Path) -> None:
    mixed = tmp_path / "mixed"
    _attempt(mixed, "student-0", True, score=0.9)
    _attempt(mixed, "student-1", True, score=1.0)
    _attempt(mixed, "student-2", True, score=0.95)
    _attempt(mixed, "student-3", False)
    _attempt(mixed, "student-4", True, status="setup_failed")  # excluded from the rate
    _attempt(mixed, "student-5", False, status="timeout", exportable=False)  # counts as a failure
    _attempt(mixed, "student-6", True, score=1.0, exportable=False)  # passed but truncated
    route, rate, chosen, failed = route_task(mixed, cap=2, drop_too_easy=True)
    assert route == ROUTE_STUDENT and rate == 4 / 6
    assert [a.rollout_dir.name for a in chosen] == ["student-1", "student-2"]
    assert [a.rollout_dir.name for a in failed] == ["student-3"]  # timeouts are not pair material

    hard = tmp_path / "hard"
    _attempt(hard, "student-0", False)
    _attempt(hard, "strong-0", True)
    route, rate, chosen, _ = route_task(hard, cap=2, drop_too_easy=True)
    assert route == ROUTE_STRONG and rate == 0 and chosen[0].source == "strong"

    easy = tmp_path / "easy"
    _attempt(easy, "student-0", True)
    assert route_task(easy, 2, True)[0] == ROUTE_TOO_EASY
    assert route_task(easy, 2, False)[0] == ROUTE_KEEP_EASY
    assert route_task(tmp_path / "empty", 2, True)[0] is None


def test_storage_markers_and_jsonl(tmp_path: Path) -> None:
    layout = RunLayout(tmp_path, 3)
    assert layout.iter_dir.name == "iter_003" and layout.previous().iteration == 2
    assert RunLayout(tmp_path, 0).previous() is None
    assert not layout.stage_done("x")
    layout.mark_done("x", {"n": 1})
    assert layout.stage_done("x") and layout.stage_summary("x") == {"n": 1}
    layout.clear_stage("x")
    assert layout.stage_summary("x") is None
    n = write_jsonl(tmp_path / "a.jsonl", [{"a": 1}, {"b": "中文"}])
    assert n == 2 and json.loads((tmp_path / "a.jsonl").read_text(encoding="utf-8").splitlines()[1]) == {"b": "中文"}


def test_error_ratio() -> None:
    assert error_ratio({"n_items": 10, "n_errors": 2}) == 0.2
    assert error_ratio({"n_items": 0, "n_errors": 0}) == 0.0
    assert error_ratio({}) == 0.0


def test_token_counter_estimate() -> None:
    assert make_counter(ExportConfig()) is None
    count = make_counter(ExportConfig(max_tokens=1000, chars_per_token=2.0))
    assert count is not None
    messages = [{"role": "user", "content": "x" * 100}]
    assert 50 < count(messages, None) < 80
    cjk = [{"role": "user", "content": "中" * 100}]
    assert count(cjk, None) > 100


def test_token_counter_needs_transformers(monkeypatch) -> None:
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "transformers":
            raise ImportError("no transformers")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="transformers"):
        make_counter(ExportConfig(max_tokens=1000, tokenizer="some/model"))


def test_export_drops_long_and_flagged_segments(tmp_path: Path) -> None:
    from trajevo.stages.export import to_records

    msgs = [{"role": "user", "content": "x" * 400}, {"role": "assistant", "content": "ok"}]
    segments = [
        {"index": 0, "kind": "main", "compacted": True, "messages": msgs, "tools": [], "issues": []},
        {"index": 1, "kind": "continuation", "compacted": False, "messages": msgs[:1] + [{"role": "assistant", "content": "y"}],
         "tools": [], "issues": ["truncated"]},
        {"index": 2, "kind": "aux", "compacted": False, "messages": msgs, "tools": [], "issues": []},
    ]
    write_json(tmp_path / "trajectory.json", {"segments": segments})
    entry = {"task_id": "t", "rollout": "tasks/t/rollouts/student-0", "source": "student", "score": 1.0}
    dropped: dict[str, int] = {}
    counter = make_counter(ExportConfig(max_tokens=1000))
    assert len(to_records(tmp_path, entry, 0, counter, 1000, dropped)) == 1 and dropped == {"issues": 1}
    dropped = {}
    assert to_records(tmp_path, entry, 0, counter, 50, dropped) == [] and dropped == {"issues": 1, "too_long": 1}
