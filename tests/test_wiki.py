"""The analysis knowledge base the desk and host analysis share: judgement from the log, facts from the runs."""
import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import subprocess
import sys
import threading

import pytest

from trajevo.core.config import load_config
from trajevo.core.state import Store
from trajevo.production.wiki import Wiki, WikiError, original_text_guard

ORIGINAL = ("Merge the duplicate customer records in the shared spreadsheet, keeping the most recent phone number, "
            "then email the regional manager a list of every account that changed owner during the quarter")


@pytest.fixture
def project(tmp_path):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text("endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n", encoding="utf-8")
    return tmp_path, config


def run_at(root, config, name, scenes, submissions=None, status="incomplete"):
    store = Store.create(root / "runs" / name, load_config(config), f"Request for {name}", 50)
    store.data.update(scenes=scenes, submissions=submissions or {}, status=status)
    if status not in ("new", "analyzing"):
        store.data["references"] = {"status": "not_applicable", "reason": "business request"}
    store.save()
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
    run_at(root, config, "r1", [{"id": "s1", "title": "Inbox", "idea": "idea:inbox-triage"},
                                {"id": "s2", "title": "Dedupe", "idea": "idea:bulk-dedupe"}],
           {"a": {"scene": "s1", "status": "accepted"},
            "b": {"scene": "s2", "status": "rejected", "evaluation": {"nop": {"passed": True}}},
            "c": {"scene": "s2", "status": "rejected", "evaluation": {"nop": {"passed": True}}}})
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
    assert "run:r1 incomplete, 2 scenes, tasks 1 accepted / 2 rejected; mostly nop passed" in pack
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


def test_the_analysis_records_through_the_command_and_the_desk_reads_it(project):
    root, config = project
    store = run_at(root, config, "r1", [], status="analyzing")
    command = [sys.executable, "-m", "trajevo.cli", "wiki", "--project", str(root), "--config", str(config), "--run", "r1"]
    done = subprocess.run([*command, "source", "crm-bench", "--title", "CRM benchmark", "--summary", "six domains"],
                          capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0 and "source:crm-bench CRM benchmark — six domains" in done.stdout  # its own draft
    assert "source:crm-bench" not in (root / ".trajevo/wiki/query_pack.md").read_text(encoding="utf-8")  # not yet shared
    own_draft = subprocess.run([*command, "show", "source:crm-bench"], capture_output=True, text=True, encoding="utf-8")
    assert own_draft.returncode == 0 and "# source:crm-bench" in own_draft.stdout
    refused = subprocess.run([*command, "lesson", "x"], capture_output=True, text=True, encoding="utf-8")
    assert refused.returncode == 2 and "needs --statement" in refused.stderr
    # Task directions are the scenes the desk plans: the analysis cannot record one.
    idea = subprocess.run([*command, "idea", "x", "--title", "A direction"], capture_output=True, text=True, encoding="utf-8")
    assert idea.returncode == 2 and "invalid choice: 'idea'" in idea.stderr
    from trajevo.interfaces.mcp import Desk, handle
    desk = Desk(root, config)

    def tool(**arguments):
        reply = handle(desk, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "wiki", "arguments": arguments}})
        return reply["result"]
    assert "source:crm-bench" not in json.loads(tool()["content"][0]["text"])["query_pack"]
    assert tool(node="source:crm-bench").get("isError")
    store.data.update(status="prepared", references={"status": "not_applicable", "reason": "business request"})
    store.save()
    assert "source:crm-bench" in json.loads(tool()["content"][0]["text"])["query_pack"]
    assert "# source:crm-bench" in json.loads(tool(node="source:crm-bench")["content"][0]["text"])["page"]
    assert tool(node="idea:none").get("isError")


def test_authors_never_receive_the_wiki(project):
    from trajevo.production.prepare import handoff_author, plan_scenes
    root, config = project
    store = run_at(root, config, "r1", [])
    store.data.update(references={"status": "not_applicable", "reason": "business request"}, inputs=[], status="analyzed")
    (store.root / "feedback.md").write_text("Route inbound requests", encoding="utf-8")
    store.save()
    (scene,) = plan_scenes(store, load_config(config), [{"id": "s1", "title": "Inbox", "prompt": "Route requests", "form": "final_answer"}])
    Wiki(root).record("lesson", "secret", {"statement": "Analysis-only finding"}, run="r1")
    author = store.root / "work/s1"
    author.mkdir(parents=True)
    handoff_author(store, load_config(config), scene, {"workspace": str(author)})
    handed = " ".join(p.read_text(encoding="utf-8", errors="replace") for p in author.rglob("*") if p.is_file())
    assert "Analysis-only finding" not in handed and not list(author.rglob("query_pack.md"))


async def test_analysis_is_given_the_wiki_and_planned_scenes_become_ideas(project, monkeypatch):
    from types import SimpleNamespace
    from analysis_output import write_analysis
    from trajevo.core.fsutil import read_json
    from trajevo.production.prepare import plan_scenes, prepare
    root, config = project
    store = run_at(root, config, "r1", [], status="new")
    store.data["target"] = None
    store.save()
    work = store.analysis_workspace
    monkeypatch.setenv("TRAJEVO_CONFIG", str(config))
    monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)

    class Client:
        async def poll(self):
            return {"status": "idle", "pending_permissions": [], "last_error": None}
        async def start(self, prompt):
            store.data["actors"]["analysis"]["session"] = "analysis"
            Wiki(root).record("source", "crm", {"title": "Customer request corpus"}, run="r1")
            assert "source:crm" not in Wiki(root).model()[0]  # a draft until the host accepts the analysis
            write_analysis(work)
            return True
        async def stop(self):
            pass
        def agent_path(self, path):
            return str(path)
    monkeypatch.setattr("trajevo.production.prepare.Paseo", lambda *args: Client())
    async def analysis(*args):
        work.mkdir(parents=True, exist_ok=True)
    assert await prepare(store, load_config(config), SimpleNamespace(analysis=analysis))
    request = read_json(work / "request.json")["wiki"]
    assert request["query_pack"].endswith("query_pack.md") and request["command"][-2:] == ["--run", "r1"]
    assert request["command"][request["command"].index("--config") + 1] == str(config.resolve())
    assert store.data["status"] == "analyzed" and (Wiki(root).root / "pages/source/crm.md").is_file()
    (scene,) = plan_scenes(store, load_config(config), [{"id": "s1", "title": "Inbox routing", "prompt": "Route requests", "form": "service_state"}])
    assert scene["idea"] == "idea:r1-s1" and (Wiki(root).root / "pages/idea/r1-s1.md").is_file()
    plan_scenes(store, load_config(config), [{"id": "s1", "title": "Inbox routing v2", "prompt": "Route requests", "form": "service_state"}])
    assert Wiki(root).model()[0]["idea:r1-s1"]["title"] == "Inbox routing v2"  # planning again updates the idea


def test_drafts_stay_private_and_originals_are_quarantined_after_extraction(project):
    from trajevo.core.state import tree_digest
    root, config = project
    store = run_at(root, config, "r1", [], status="analyzing")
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
    store.data.update(status="prepared", references={"status": "ready", "reason": "source extracted", "sha256": tree_digest(texts)})
    store.save()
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
    later = run_at(root, config, "later", [], status="analyzing")
    texts = later.analysis_workspace / "references/texts"
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(ORIGINAL, encoding="utf-8")
    wiki.regenerate()
    assert "lesson:late-copy" not in wiki.model()[0] and not page.exists()
    public = [wiki.root / "query_pack.md", wiki.root / "index.md", *wiki.root.glob("pages/*/*.md")]
    assert all(ORIGINAL not in path.read_text(encoding="utf-8") for path in public)


def test_source_checks_include_working_texts_while_the_frozen_copy_is_incomplete(project):
    root, config = project
    store = run_at(root, config, "r1", [], status="analyzing")
    texts = store.analysis_workspace / "references/texts"
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(ORIGINAL, encoding="utf-8")
    (store.root / "references/texts").mkdir(parents=True)  # freezing has started, but no files arrived
    with pytest.raises(WikiError, match="copies original task material"):
        original_text_guard(root, load_config(config))(ORIGINAL)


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
