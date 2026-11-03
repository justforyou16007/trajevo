import json
import subprocess
import sys

import pytest

from trajevo.agents import notes


def test_notes_replay_append_only_events_and_updates_merge(tmp_path):
    root = tmp_path / "notes"
    notes.append(root, "problem", "short-timeout", {"title": "solver times out", "task": "./tasks/audit/", "severity": "high",
                                                     "source": "solver", "evidence": "timed out at 180s"}, False)
    with pytest.raises(ValueError, match="exists"):
        notes.append(root, "problem", "short-timeout", {"title": "again"}, False)
    notes.append(root, "problem", "short-timeout", {"status": "fixed", "evidence": "removed agent timeout"}, True)
    nodes = notes.load(root)
    problem = nodes["problem:short-timeout"]
    assert problem["task"] == "tasks/audit" and problem["status"] == "fixed" and problem["title"] == "solver times out"
    assert problem["evidence"] == ["timed out at 180s", "removed agent timeout"]
    assert len((root / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_notes_reject_bad_choices_slugs_and_dangling_references(tmp_path):
    root = tmp_path / "notes"
    with pytest.raises(ValueError, match="slug"):
        notes.append(root, "lesson", "Bad Slug", {"statement": "x"}, False)
    with pytest.raises(ValueError, match="needs --title"):
        notes.append(root, "idea", "variant", {"addresses": []}, False)
    with pytest.raises(ValueError, match="severity"):
        notes.append(root, "problem", "p", {"title": "t", "severity": "urgent"}, False)
    with pytest.raises(ValueError, match="unknown problem"):
        notes.append(root, "idea", "variant", {"title": "harder variant", "addresses": ["missing"]}, False)
    assert not (root / "events.jsonl").exists()


def test_malformed_or_foreign_events_are_ignored(tmp_path):
    root = tmp_path / "notes"
    root.mkdir()
    (root / "events.jsonl").write_text("\n".join([
        "{torn line", json.dumps({"kind": "secret", "slug": "x", "fields": {}}),
        json.dumps({"kind": "lesson", "slug": "../escape", "fields": {"statement": "x"}}),
        json.dumps({"kind": "lesson", "slug": "ok", "fields": {"statement": "keep me", "unknown": "x"}}),
        json.dumps({"kind": "problem", "slug": "untitled", "fields": {}}),
        json.dumps({"kind": ["lesson"], "slug": "listy", "fields": {}}),
        json.dumps({"kind": "lesson", "slug": "kept", "fields": {"statement": "Docker Desktop rejects no-network"}})]) + "\n", encoding="utf-8")
    assert list(notes.load(root)) == ["lesson:kept"]
    assert "lesson:kept" in notes.render_pack(notes.load(root))
    with (root / "events.jsonl").open("ab") as fh:
        fh.write(b'{"kind": "lesson", "slug": "torn"')  # an interrupted append
    notes.append(root, "lesson", "after", {"statement": "written after the torn line"}, False)
    assert list(notes.load(root)) == ["lesson:kept", "lesson:after"]


def test_pack_is_deterministic_prioritised_and_bounded(tmp_path):
    root = tmp_path / "notes"
    notes.append(root, "problem", "weak-tests", {"title": "nop passes", "task": "tasks/audit", "severity": "high"}, False)
    notes.append(root, "problem", "unclear", {"title": "instruction omits rounding", "severity": "low"}, False)
    notes.append(root, "idea", "rounding", {"title": "state rounding rule", "addresses": ["unclear"]}, False)
    notes.append(root, "idea", "giant-task", {"title": "merge all audits", "outcome": "rejected"}, False)
    notes.append(root, "lesson", "network", {"statement": "Docker Desktop rejects no-network"}, False)
    facts = {"progress": "target 2 · qualifying 0 · submissions left 30",
             "tasks": [{"task": "tasks/audit", "status": "rejected", "detail": "nop passed"},
                       {"task": "tasks/late", "status": "evaluating", "detail": "evaluating"}]}
    others = {"s2": {"lesson:x": {"kind": "lesson", "slug": "x", "statement": "pin images"}}}
    pack = notes.render_pack(notes.load(root), facts, others)
    assert pack == notes.render_pack(notes.load(root), facts, others)
    lines = pack.splitlines()
    assert lines[0].startswith("progress: target 2")
    assert lines[1].startswith("- tasks/audit rejected: nop passed · problem:weak-tests [high]")
    assert lines[2] == "- tasks/late evaluating"
    assert lines.index("- open problem:unclear [low] instruction omits rounding") < lines.index("- avoid idea:giant-task (rejected) merge all audits")
    assert lines[-1] == "- (scene s2, data) lesson:x pin images"
    for index in range(40):
        notes.append(root, "lesson", f"l{index:02}", {"statement": "a fairly long lesson statement " * 4}, False)
    bounded = notes.render_pack(notes.load(root), facts, limit=900)
    assert len(bounded) <= 900 and bounded.splitlines()[-1].startswith("(+") and bounded.splitlines()[0].startswith("progress:")


def test_command_line_writes_projections_and_reads_host_facts(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / ".trajevo/host").mkdir(parents=True)
    (workspace / ".trajevo/host/facts.json").write_text(json.dumps({"progress": "target 1 · qualifying 0"}), encoding="utf-8")
    run = lambda *args: subprocess.run([sys.executable, "-m", "trajevo.agents.notes", "--dir", str(workspace / "notes"), *args],
                                       capture_output=True, text=True, encoding="utf-8")
    created = run("problem", "p1", "--title", "verifier rejects valid json", "--source", "verifier", "--task", "tasks/a")
    assert created.returncode == 0 and "progress: target 1" in created.stdout
    assert run("idea", "fix", "--title", "parse json leniently", "--addresses", "p1").returncode == 0
    refused = run("idea", "fix", "--title", "again")
    assert refused.returncode == 2 and "--update" in refused.stderr
    assert "**problem:p1** verifier rejects valid json" in (workspace / "notes/notes.md").read_text(encoding="utf-8")
    assert (workspace / "notes/pack.md").read_text(encoding="utf-8").startswith("progress:")
