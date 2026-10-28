"""Skill scripts: corpus-ingest and direction-ledger."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

from conftest import REPO
from trajevo.storage import write_json, write_jsonl


def _load(skill: str, script: str):
    path = REPO / "skills" / skill / "scripts" / f"{script}.py"
    spec = importlib.util.spec_from_file_location(f"{skill}_{script}", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


ingest = _load("corpus-ingest", "ingest")
ledger = _load("direction-ledger", "ledger")


def test_corpus_ingest_dedupes_records_sources_and_quarantines(tmp_path: Path) -> None:
    batch, corpus = tmp_path / "batch", tmp_path / "corpus"
    batch.mkdir()
    (batch / "a.csv").write_bytes(b"region,revenue\r\nnorth,10\r\n")
    (batch / "copy.csv").write_bytes(b"region,revenue\nnorth,10\n")  # same content once normalized
    (batch / "contact.md").write_text("call 13812345678 or mail a@b.com", encoding="utf-8")
    (batch / "orphan.txt").write_text("no source", encoding="utf-8")
    (tmp_path / "abs.txt").write_text("outside the batch", encoding="utf-8")
    write_jsonl(batch / "manifest.jsonl", [
        {"file": "a.csv", "source": "https://example.org/a", "domain": "finance", "material_type": "table"},
        {"file": "copy.csv", "source": "https://example.org/b", "domain": "finance", "material_type": "table"},
        {"file": "contact.md", "source": "https://example.org/c", "domain": "hr", "material_type": "notice"},
        {"file": "orphan.txt"},
        {"file": "../escape.txt", "source": "x"},
        {"file": str(tmp_path / "abs.txt"), "source": "x"},
    ])
    report = ingest.add(batch, corpus)
    assert len(report["added"]) == 2 and report["duplicates"] == ["copy.csv"]
    assert {r["reason"] for r in report["rejected"]} == {"no source", "missing file"} and len(report["rejected"]) == 3
    pii = next(iter(report["pii"].values()))
    assert pii == {"email": 1, "cn_mobile": 1}
    stored = next(p for p in (corpus / "finance").iterdir())
    assert stored.read_bytes() == b"region,revenue\nnorth,10\n"
    assert [r["domain"] for r in ingest.find(corpus, "finance", "table", None)] == ["finance"]
    write_json(corpus / ".leakage.json", {"flagged": [stored.relative_to(corpus).as_posix()]})
    assert ingest.quarantine(corpus)["quarantined"] == [stored.relative_to(corpus).as_posix()]
    assert ingest.find(corpus, "finance", None, None) == []  # quarantined files are never offered to build
    assert not stored.exists() and (tmp_path / "corpus.quarantine" / stored.relative_to(corpus)).exists()


def _iteration(run_root: Path, n: int, category: str, kind: str = "new_capability", **extra) -> None:
    it = run_root / f"iter_{n:03d}"
    d = {"id": f"d{n}", "category": category, "description": "x", "language": "en", "kind": kind, **extra}
    write_json(it / "feedback" / "directions.json", {"directions": [d]})
    write_json(it / "tasks" / f"d{n}-1" / "direction.json", d)
    write_json(it / "curate" / "difficulty.json", {f"d{n}-1": {"pass_rate": 0.5}})
    write_jsonl(it / "export" / "sft.jsonl", [{"meta": {"category": category}}] * 3)


def test_ledger_records_iterations_and_evaluations(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    eval0 = tmp_path / "e0.json"
    write_json(eval0, {"cat-a": {"score": 0.40, "n": 20}, "cat-b": {"score": 0.70, "n": 10}})
    ledger.record_eval(run_root, 0, eval0)
    _iteration(run_root, 0, "cat-a")
    ledger.record(run_root, 0)
    eval1 = tmp_path / "e1.json"
    write_json(eval1, {"cat-a": {"score": 0.55, "n": 20}, "cat-b": {"score": 0.70, "n": 10}})
    ledger.record_eval(run_root, 1, eval1)
    _iteration(run_root, 1, "cat-b", kind="hardening", derived_from="iter_000/tasks/d0-1", round=1)
    ledger.record(run_root, 1)
    _iteration(run_root, 2, "cat-b", kind="easing", derived_from="iter_001/tasks/d1-1", round=2)
    ledger.record(run_root, 2)
    events = run_root / "ledger" / "events.jsonl"
    text = ledger.summary(events)
    assert "✔ cat-a | 0 | 3 | 0.40→0.55" in text
    assert "? cat-b | 1,2 | 6" in text  # practised, no evaluation since
    assert "iter_000/tasks/d0-1: 2 (easing)" in text  # the chain is shown by its root
    pending = ledger.summary(events, pending_eval=(3, {"cat-b": {"score": 0.8, "n": 10}}))
    assert "✔ cat-b | 1,2 | 6 | 0.70→0.80" in pending  # this iteration's eval before it is recorded
    assert len(ledger.summary(events, max_chars=60)) <= 60 + 30


def test_ledger_gives_a_verdict_for_seed_directions_practised_before_any_eval(tmp_path: Path) -> None:
    run_root = tmp_path / "runs"
    _iteration(run_root, 0, "cat-a")
    ledger.record(run_root, 0)
    for n, score in ((1, 0.40), (2, 0.30)):
        write_json(tmp_path / f"e{n}.json", {"cat-a": {"score": score, "n": 10}})
        ledger.record_eval(run_root, n, tmp_path / f"e{n}.json")
    assert "✘ cat-a | 0 | 3 | 0.40→0.30" in ledger.summary(run_root / "ledger" / "events.jsonl")


def test_ledger_rejects_a_malformed_eval_summary(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    write_json(bad, {"cat-a": 0.5})
    proc = subprocess.run([sys.executable, str(REPO / "skills" / "direction-ledger" / "scripts" / "ledger.py"),
                           "eval", "--run-root", str(tmp_path), "--iter", "0", "--file", str(bad)],
                          capture_output=True)
    assert proc.returncode != 0 and b"score" in proc.stderr
    assert not (tmp_path / "ledger" / "events.jsonl").exists()


def test_new_skills_pass_the_skill_check() -> None:
    from trajevo.check import check_skill

    for name in ("corpus-ingest", "direction-ledger"):
        assert check_skill(REPO / "skills" / name) == [], name
