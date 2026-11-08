"""The project's knowledge base the desk conversations and producers share: judgement from the log, facts from the runs."""
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import subprocess
import sys
import threading

import pytest

from trajevo.core.config import load_config
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store, tree_digest
from trajevo.production.wiki import Wiki, WikiError, original_text_guard

ORIGINAL = ("Merge the duplicate customer records in the shared spreadsheet, keeping the most recent phone number, "
            "then email the regional manager a list of every account that changed owner during the quarter")


@pytest.fixture
def project(tmp_path):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text("endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n", encoding="utf-8")
    return tmp_path, config


def run_at(root, config, name, directions, submissions=None, status="incomplete", declared=True):
    store = Store.create(root / "runs" / name, load_config(config), f"Request for {name}")
    store.data["status"] = status
    store.save()
    write_json(store.root / "directions.json", directions)
    for key, item in (submissions or {}).items():
        store.save_submission(key, item)
    if declared:
        write_json(store.root / "references/scope.json", {"status": "not_applicable", "reason": "business request"})
    return store


def test_judgement_comes_from_the_log_and_results_from_the_runs(project):
    root, config = project
    wiki = Wiki(root)
    wiki.record("source", "crm-bench", {"title": "CRM automation benchmark", "summary": "800 tasks across 6 domains"}, run="r1")
    wiki.record("idea", "inbox-triage", {"title": "Route inbox requests to the right system"}, run="r1")
    wiki.record("idea", "bulk-dedupe", {"title": "Deduplicate contact sheets"}, run="r1")
    wiki.record("problem", "entity-leak", {"title": "Feedback names source entities", "severity": "high"}, run="r1")
    wiki.link("idea:inbox-triage", "source:crm-bench", "inspired_by", run="r1")
    wiki.link("idea:bulk-dedupe", "problem:entity-leak", "addresses", run="r1")
    with pytest.raises(WikiError, match="addresses links idea/lesson to problem"):
        wiki.link("idea:bulk-dedupe", "source:crm-bench", "addresses", run="r1")
    with pytest.raises(WikiError, match="unknown node"):
        wiki.link("idea:missing", "source:crm-bench", "inspired_by", run="r1")
    with pytest.raises(WikiError, match="exists; pass --update"):
        wiki.record("idea", "inbox-triage", {"title": "again"}, run="r1")
    with pytest.raises(WikiError, match="has no field"):
        wiki.record("lesson", "counts", {"statement": "x", "target": "200"}, run="r1")  # operator choices are not fields
    run_at(root, config, "r1", [{"id": "s1", "title": "Inbox", "brief": "b", "count": 1, "idea": "idea:inbox-triage"},
                                {"id": "s2", "title": "Dedupe", "brief": "b", "count": 1, "idea": "idea:bulk-dedupe"}],
           {"a": {"direction": "s1", "task": "a", "status": "accepted"},
            "b": {"direction": "s2", "task": "b", "status": "rejected", "nop": {"passed": True}},
            "c": {"direction": "s2", "task": "c", "status": "rejected", "nop": {"passed": True}}})
    # A model cannot write results: a forged run event is not a valid record, and a torn line is skipped.
    with (wiki.root / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"op": "record", "kind": "run", "slug": "r1", "fields": {"status": "completed"}}) + "\n" + '{"op": "rec')
    nodes, edges = wiki.model()
    assert nodes["run:r1"]["status"] == "incomplete" and "target" not in json.dumps(nodes["run:r1"])
    assert nodes["idea:inbox-triage"]["result"] == "effective" and nodes["idea:bulk-dedupe"]["result"] == "ineffective"
    assert {"type": "tested_by", "from": "idea:inbox-triage", "to": "run:r1", "derived": True} in edges
    pack = wiki.regenerate()
    assert pack.splitlines()[0] == "1 open problems · 1 effective and 1 ineffective ideas · 1 sources · 1 runs"
    assert "problem:entity-leak [high]" in pack and "✘ idea:bulk-dedupe" in pack
    assert "run:r1 incomplete, 2 directions, tasks 1 accepted / 2 rejected; mostly doing nothing passed" in pack
    assert "avoid idea:bulk-dedupe" in pack
    page = (wiki.root / "pages/idea/inbox-triage.md").read_text(encoding="utf-8")
    assert "result from runs: effective" in page and "→ inspired_by source:crm-bench" in page and "← supports run:r1" in page
    assert "[run:r1](pages/run/r1.md)" in (wiki.root / "index.md").read_text(encoding="utf-8")


def test_the_pack_stays_short(project):
    root, config = project
    run_at(root, config, "r1", [])
    wiki = Wiki(root)
    for n in range(80):
        wiki.record("lesson", f"lesson-{n:02}", {"statement": f"Lesson number {n} about writing clear acceptance checks"}, run="r1")
    pack = wiki.pack()
    assert len(pack) <= 2000 and pack.endswith("more; see index.md)")


def test_original_task_text_cannot_enter_the_wiki(project):
    root, config = project
    store = run_at(root, config, "r1", [])
    (store.root / "references/texts").mkdir(parents=True)
    (store.root / "references/texts/t1.txt").write_text(ORIGINAL, encoding="utf-8")
    guard = original_text_guard(root, load_config(config))
    wiki = Wiki(root)
    with pytest.raises(WikiError, match="copies original task material"):
        wiki.record("idea", "copy", {"title": "Merge", "description": ORIGINAL}, run="r1", guard=guard)
    wiki.record("idea", "own", {"title": "Reconcile contact records owned by several teams"}, run="r1", guard=guard)
    assert sorted(wiki.model()[0]) == ["idea:own", "run:r1"]


def test_the_desk_and_producers_record_through_the_command(project):
    root, config = project
    store = run_at(root, config, "r1", [], status="new", declared=False)
    command = [sys.executable, "-m", "trajevo.cli", "--project", str(root), "--config", str(config), "wiki", "--run", "r1"]
    done = subprocess.run([*command, "source", "crm-bench", "--title", "CRM benchmark", "--summary", "six domains"],
                          capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0 and "source:crm-bench CRM benchmark — six domains" in done.stdout  # its own draft
    assert "source:crm-bench" not in (root / ".trajevo/wiki/query_pack.md").read_text(encoding="utf-8")  # not yet shared
    refused = subprocess.run([*command, "lesson", "x"], capture_output=True, text=True, encoding="utf-8")
    assert refused.returncode == 2 and "needs --statement" in refused.stderr
    write_json(store.root / "references/scope.json", {"status": "not_applicable", "reason": "business request"})
    shown = subprocess.run([*command[:-2], "--run", "desk", "show", "source:crm-bench"], capture_output=True, text=True, encoding="utf-8")
    assert shown.returncode == 0 and "# source:crm-bench" in shown.stdout  # published once the run declared its references


def test_drafts_stay_private_and_originals_are_quarantined_after_they_are_declared(project):
    root, config = project
    store = run_at(root, config, "r1", [], status="new", declared=False)
    wiki = Wiki(root, load_config(config))
    wiki.record("idea", "early-copy", {"title": "Customer operations", "description": ORIGINAL}, run="r1")
    wiki.record("source", "crm", {"title": "Customer operations source"}, run="r1")
    wiki.record("idea", "own", {"title": "Reconcile contact records across teams"}, run="r1")
    wiki.link("idea:own", "source:crm", "inspired_by", run="r1", evidence=ORIGINAL)
    assert "idea:early-copy" in wiki.model(pending_run="r1")[0]
    assert "idea:early-copy" not in wiki.model()[0]
    assert not (wiki.root / "pages/idea/early-copy.md").exists()
    texts = store.root / "references/texts"
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(ORIGINAL, encoding="utf-8")
    write_json(store.root / "references/scope.json", {"status": "ready", "reason": "source extracted", "sha256": tree_digest(texts)})
    wiki.regenerate()
    nodes, edges = wiki.model()
    assert "idea:early-copy" not in nodes and {"idea:own", "source:crm"} <= nodes.keys()
    assert not any(edge.get("evidence") == ORIGINAL for edge in edges)
    assert not (wiki.root / "pages/idea/early-copy.md").exists()
    # A corrected entry can be published without deleting its private history.
    wiki.record("idea", "early-copy", {"description": "Independently plan customer record reconciliation."}, run="r1", update=True)
    assert "idea:early-copy" in wiki.model()[0]
    assert ORIGINAL in (wiki.root / "events.jsonl").read_text(encoding="utf-8")


def test_new_sources_recheck_previously_published_pages_and_run_requests(project):
    root, config = project
    earlier = run_at(root, config, "earlier", [])
    earlier.data["prompt"] = ORIGINAL
    earlier.save()
    wiki = Wiki(root, load_config(config))
    wiki.record("lesson", "late-copy", {"statement": ORIGINAL}, run="earlier")
    page = wiki.root / "pages/lesson/late-copy.md"
    assert page.is_file()
    later = run_at(root, config, "later", [], status="new", declared=False)
    texts = later.root / "references/texts"
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(ORIGINAL, encoding="utf-8")  # written by the desk, not declared yet
    wiki.regenerate()
    assert "lesson:late-copy" not in wiki.model()[0] and not page.exists()
    public = [wiki.root / "query_pack.md", wiki.root / "index.md", *wiki.root.glob("pages/*/*.md")]
    assert all(ORIGINAL not in path.read_text(encoding="utf-8") for path in public)


def test_concurrent_rebuilds_keep_existing_pages_readable_and_serialize_writers(project, monkeypatch):
    import trajevo.production.wiki as module
    root, config = project
    run_at(root, config, "r1", [])
    wiki = Wiki(root)
    for slug in ("first", "second"):
        wiki.record("lesson", slug, {"statement": f"Independent {slug} finding"}, run="r1")
    entered, release = threading.Event(), threading.Event()
    write = module.write_text
    def pause(path, text):
        if path.name == "first.md" and not release.is_set():
            entered.set()
            assert release.wait(10), "rebuild was never released"
        write(path, text)
    monkeypatch.setattr(module, "write_text", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        rebuilding = pool.submit(Wiki(root).regenerate)
        try:
            assert entered.wait(10)
            for slug in ("first", "second"):
                assert f"Independent {slug} finding" in (wiki.root / f"pages/lesson/{slug}.md").read_text(encoding="utf-8")
            writing = pool.submit(Wiki(root).record, "lesson", "third", {"statement": "Independent third finding"}, run="r1")
            with pytest.raises(FutureTimeout):
                writing.result(timeout=0.2)
        finally:
            release.set()
        rebuilding.result(timeout=10)
        writing.result(timeout=10)
    nodes, _ = Wiki(root).model()
    assert {"lesson:first", "lesson:second", "lesson:third"} <= nodes.keys()
    assert "lesson:third" in (wiki.root / "index.md").read_text(encoding="utf-8")
