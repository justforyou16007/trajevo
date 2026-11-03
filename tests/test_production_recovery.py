import asyncio

import pytest

from trajevo.core.config import Config, Endpoint
from trajevo.core.fsutil import read_json, write_json
from trajevo.production.pipeline import Pipeline
from trajevo.core.state import Store
from trajevo.agents.threads import Thread


@pytest.mark.parametrize("fail", [False, True])
async def test_resume_retries_all_queued_errors_but_pauses_on_a_new_infrastructure_error(tmp_path, monkeypatch, fail):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")},
                    harbor={"concurrency":1}, paseo={"poll_s":.001}, budget={"author_nudges":0})
    store = Store.create(tmp_path / "run", config, "Create original order scenarios", 5)
    store.data["scenes"] = [{"id":"s1", "title":"Order audit", "prompt":"Reconcile orders", "materials":[]}]
    work = store.root / "work/s1"
    for name in ("a", "b"):
        write_json(work / ".trajevo/requests" / f"{name}.json", {"task":name})
        store.data.setdefault("requests", {})[f"s1/{name}"] = {"status":"infrastructure_error", "retryable":True}
    thread = Thread(store.root, "s1")  # the live author already received its brief before the interruption
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    processed, stopped, sent = [], [], []
    monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)
    pipeline = Pipeline(store, config)
    pipeline.harbor.retry_failed = True

    async def ready(*args):
        return True

    async def author(scene, role):
        actor = {"location":"container", "role":role, "workspace":str(work), "url":"http://127.0.0.1:1",
                 "handoff_complete":True, "session":"own-session", "epoch":1}
        store.data["actors"][scene] = actor
        return actor

    class Client:
        def __init__(self, *args): pass
        def agent_path(self, path): return str(path)
        async def poll(self):
            return {"status":"running" if len(processed)<2 else "idle", "pending_permissions":[]}
        async def start(self, *args):
            pytest.fail("resume must reattach its existing live author")
        async def send(self, path):
            sent.append(path.read_text(encoding="utf-8"))
        async def stop(self):
            stopped.append(True)

    async def submit(scene, request):
        processed.append(request["task"])
        await asyncio.sleep(0)
        return {"status":"infrastructure_error" if fail else "rejected", "retryable":fail}

    monkeypatch.setattr("trajevo.production.pipeline.prepare", ready)
    monkeypatch.setattr("trajevo.production.pipeline.Paseo", Client)
    monkeypatch.setattr(pipeline.deployment, "gateway", ready)
    monkeypatch.setattr(pipeline.deployment, "author", author)
    monkeypatch.setattr(pipeline.harbor, "preflight", ready)
    monkeypatch.setattr(pipeline, "submit", submit)
    await asyncio.wait_for(pipeline.produce(), 3)
    contract = read_json(work / "request.json")
    assert contract["scene"]["prompt"] == "Reconcile orders" and contract["global_target"] == 5
    assert processed == (["a"] if fail else ["a", "b"])
    assert store.data["status"] == ("infrastructure_error" if fail else "incomplete")
    assert stopped == [True]
    if not fail:  # both reports reach the idle author together in its own session
        (message,) = sent
        assert "request `a`" in message and "request `b`" in message and "## Your notes pack" in message
