"""The command line the desk and producers work with."""
import json

import pytest

from conftest import config
from trajevo import cli
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store
from trajevo.production import references


def run(project, *argv, env=None, monkeypatch=None):
    args = cli.parser().parse_args(["--project", str(project), *argv])
    import asyncio
    return asyncio.run(cli.dispatch(args))


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "load_config", lambda path: config())
    for name in ("TRAJEVO_RUN", "TRAJEVO_DIRECTION"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_a_run_is_created_declared_and_planned(project, tmp_path):
    material = tmp_path / "bench.jsonl"
    material.write_text('{"id": 1}\n')
    created = run(project, "new", "bench-tasks", "--prompt", "Tasks like the bench", "--input", str(material))
    store = Store(project / "runs/bench-tasks")
    assert created["run"] == "bench-tasks" and store.data["inputs"] == [str(material.resolve())]
    with pytest.raises(ConfigError, match="does not exist"):
        run(project, "new", "other", "--prompt", "x", "--input", str(tmp_path / "missing"))
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "t1.txt").write_text("An original task about clearing the ledger. " * 10)
    declared = run(project, "references", "bench-tasks", "--texts", str(texts), "--reason", "the bench's tasks")
    assert declared["status"] == "ready" and declared["count"] == 1
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"target": 3, "directions": [{"id": "ledger", "brief": "Ledger work", "count": 3}]}))
    assert run(project, "plan", "bench-tasks", str(plan))["directions"][0]["count"] == 3
    assert (store.layout.plan / "target.json").is_file() and store.target() == 3
    status = run(project, "status", "bench-tasks")
    assert status["directions"][0]["accepted_tasks"] == 0 and status["load"]["producers"] == 8
    assert run(project, "status")["runs"][0]["run"] == "bench-tasks"
    assert run(project, "load", "bench-tasks", "--trials", "3")["load"]["trials"] == 3


def test_the_reference_corpus_is_frozen_once_submissions_use_it(project, tmp_path):
    run(project, "new", "r", "--prompt", "x")
    store = Store(project / "runs/r")
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "a.txt").write_text("An original task about invoices and refunds. " * 10)
    run(project, "references", "r", "--texts", str(texts), "--reason", "originals")
    store.save_submission("k", {"direction": "d", "task": "t", "status": "rejected"})
    (texts / "b.txt").write_text("Another original task. " * 10)
    with pytest.raises(ConfigError, match="fork it"):
        run(project, "references", "r", "--texts", str(texts), "--reason", "originals")
    with pytest.raises(ConfigError, match="changed"):
        references.index(store, config())


def test_producers_declare_themselves_and_share_claims_and_notes(project, monkeypatch):
    run(project, "new", "r", "--prompt", "x")
    store = Store(project / "runs/r")
    store.data["assignments"]["ledger-a001"] = {"id": "ledger-a001", "direction": "ledger", "kind": "fresh", "status": "running"}
    store.save()
    monkeypatch.setenv("TRAJEVO_RUN", "r")
    monkeypatch.setenv("TRAJEVO_DIRECTION", "ledger")
    with pytest.raises(ConfigError, match="TRAJEVO_ASSIGNMENT"):
        run(project, "blocked", "Which bank?")
    monkeypatch.setenv("TRAJEVO_ASSIGNMENT", "ledger-a001")
    assert run(project, "blocked", "Which bank?")["status"] == "blocked"
    assert read_json(project / "runs/r/work/ledger/ledger-a001/.trajevo/status.json")["note"] == "Which bank?"
    run(project, "claim", "duplicate debits across two\nledgers")
    run(project, "note", "seed amounts in cents")
    assert (project / "runs/r/work/ledger/claims.md").read_text(encoding="utf-8") == "- [ledger-a001] duplicate debits across two ledgers\n"
    assert "seed amounts in cents" in (project / "runs/r/work/ledger/notes.md").read_text(encoding="utf-8")


def test_another_conversations_run_needs_take_over(project, monkeypatch, tmp_path):
    monkeypatch.setenv("PASEO_AGENT_ID", "desk-1")
    monkeypatch.setattr("trajevo.interfaces.desk.desk_project", lambda cfg: "proj")
    run(project, "new", "r", "--prompt", "x")
    assert Store(project / "runs/r").data["desk"] == {"agent": "desk-1", "project": "proj"}
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"target": 1, "directions": [{"id": "a", "brief": "b", "count": 1}]}))
    monkeypatch.setenv("PASEO_AGENT_ID", "desk-2")
    with pytest.raises(ConfigError, match="another desk conversation"):
        run(project, "plan", "r", str(plan))
    assert run(project, "plan", "r", str(plan), "--take-over")["directions"]


def test_a_message_waits_for_the_producer_and_wakes_a_stopped_run(project, monkeypatch, tmp_path):
    run(project, "new", "r", "--prompt", "x")
    write_json(project / "runs/r/plan/directions.json", [{"id": "a", "title": "a", "brief": "b", "count": 1}])
    launched = []
    monkeypatch.setattr(cli.runs, "launch", lambda store, path, owner=None: launched.append(store.root.name))
    store = Store(project / "runs/r")
    store.data["status"] = "incomplete"
    store.save()
    assert run(project, "tell", "r", "a", "Make the next tasks harder.") == {"queued": True, "run_started": True}
    assert launched == ["r"]
    with pytest.raises(ConfigError, match="no direction"):
        run(project, "tell", "r", "missing", "hi")
