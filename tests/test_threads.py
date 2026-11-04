import asyncio
import json

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import read_json, write_json
from trajevo.production.pipeline import Pipeline
from trajevo.production.prepare import prepare
from trajevo.core.state import Store
from trajevo.agents.threads import Thread, compose, deliver, observe, report_body, user_body


class Client:
    """A Paseo stand-in whose agent is running until told otherwise."""
    def __init__(self, status="idle"):
        self.status, self.sent, self.started, self.stopped = status, [], [], 0
        self.actor = {}
    def agent_path(self, path):
        return str(path)
    async def poll(self):
        return {"status": self.status, "pending_permissions": [], "last_error": None}
    async def start(self, prompt):
        self.started.append(prompt)
        self.actor["session"] = "session"
        return True
    async def send(self, path):
        self.sent.append(path.read_text(encoding="utf-8"))
    async def stop(self):
        self.stopped += 1


def test_thread_queues_merges_and_keeps_only_the_newest_brief(tmp_path):
    thread = Thread(tmp_path, "s1")
    first = thread.queue("brief", "old session brief", 1)
    thread.queue("brief", "new session brief", 2)
    thread.queue("report", "task a rejected", 2)
    text = compose(thread.pending(), "## Your notes pack\n\n(no notes yet)")
    assert "new session brief" in text and "old session brief" not in text
    assert text.index("new session brief") < text.index("task a rejected") < text.index("notes pack")
    assert [m["seq"] for m in Thread(tmp_path, "s1").pending()] == [first, first + 1, first + 2]
    with pytest.raises(ValueError):
        thread.queue("shout", "x", 1)


async def test_definite_send_failures_requeue_but_uncertain_ones_are_never_resent(tmp_path):
    workspace = tmp_path / "outbox"
    thread, actor = Thread(tmp_path, "s1"), {"session": "s"}
    thread.queue("report", "first", 1)
    class Failing(Client):
        def __init__(self, error):
            super().__init__()
            self.error = error
        async def send(self, path):
            raise self.error
    with pytest.raises(RuntimeError):
        await deliver(thread, Failing(RuntimeError("paseo send failed (1)")), actor, workspace)
    assert [m["body"] for m in thread.pending()] == ["first"]
    with pytest.raises(asyncio.TimeoutError):
        await deliver(thread, Failing(asyncio.TimeoutError()), actor, workspace)
    assert thread.pending() == []  # the session may have received it: never send it twice
    thread.queue("user", user_body("please add a harder variant"), 1)
    client = Client()
    assert await deliver(thread, client, actor, workspace)
    assert len(client.sent) == 1 and "harder variant" in client.sent[0] and "first" not in client.sent[0]
    assert not await deliver(thread, client, actor, workspace)
    assert (workspace / "inbox").is_dir() and actor["turn"]["seen_running"] is False


async def test_first_delivery_starts_the_session_with_a_pointer_to_the_inbox(tmp_path):
    thread, client = Thread(tmp_path, "analysis"), Client()
    client.actor = actor = {}
    thread.queue("brief", "Read request.json", 1)
    assert await deliver(thread, client, actor, tmp_path / "outbox")
    (prompt,) = client.started
    assert prompt.startswith("Read the host message in ") and "inbox" in prompt and actor["session"] == "session"
    assert client.sent == []  # the launch itself carried the message


def test_a_just_messaged_agent_counts_as_running_until_it_starts_or_the_grace_ends(monkeypatch):
    actor = {"turn": {"sent_at": 1000.0, "seen_running": False}}
    monkeypatch.setattr("trajevo.agents.threads.time.time", lambda: 1010.0)
    assert observe(actor, {"status": "idle"}) == "running"
    assert observe(actor, {"status": "running"}) == "running" and actor["turn"]["seen_running"]
    assert observe(actor, {"status": "idle"}) == "idle" and "turn" not in actor
    actor["turn"] = {"sent_at": 1000.0, "seen_running": False}
    monkeypatch.setattr("trajevo.agents.threads.time.time", lambda: 1100.0)
    assert observe(actor, {"status": "idle"}) == "idle"


def test_user_messages_are_bounded_and_reports_summarise_the_evidence():
    with pytest.raises(ValueError):
        user_body("   ")
    with pytest.raises(ValueError):
        user_body("x" * 9000)
    report = {"task": "s1-audit-1", "status": "rejected", "budget_counted": True, "remaining_trajectories": 2,
              "evaluation": {"review": {"graded": True, "passed": False, "failed": [{"criterion": "anti_cheating", "explanation": "tests read outputs only"}]},
                             "attempts": [{"graded": True, "passed": False, "score": 0, "transcript": ".trajevo/rollouts/k/solver-001.md"}]}}
    body = report_body("s1/abc", "tasks/audit", report)
    assert "`tasks/audit`" in body and "anti_cheating: tests read outputs only" in body and "solver-001.md" in body
    assert "`.trajevo/host/reports/abc.json`" in body and "submission budget used" in body


def production(tmp_path, **budget):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="upstream-private-key")},
                    harbor={"concurrency": 1}, paseo={"poll_s": .001}, budget={"author_nudges": 1, **budget})
    store = Store.create(tmp_path / "run", config, "Create original order scenarios", 2)
    store.data["scenes"] = [{"id": "s1", "title": "Order audit", "prompt": "Reconcile orders", "materials": []}]
    store.data["references"] = {"status": "not_applicable", "reason": "business request"}
    store.save()
    return store, config


def wire(store, config, monkeypatch, client, submit=None, summary=None):
    monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)
    pipeline = Pipeline(store, config)
    work = store.root / "work/s1"
    async def ready(*args):
        return True
    async def author(scene, role):
        actor = store.data["actors"].setdefault(scene, {"location": "container", "role": role, "workspace": str(work),
                                                         "url": "http://127.0.0.1:1", "handoff_complete": True})
        client.actor = actor
        return actor
    monkeypatch.setattr("trajevo.production.pipeline.prepare", ready)
    monkeypatch.setattr("trajevo.production.pipeline.Paseo", lambda *args: client)
    monkeypatch.setattr(pipeline.deployment, "gateway", ready)
    monkeypatch.setattr(pipeline.deployment, "author", author)
    monkeypatch.setattr(pipeline.harbor, "preflight", ready)
    if submit:
        monkeypatch.setattr(pipeline, "submit", submit)
    return pipeline, work


async def test_idle_author_is_checked_in_a_bounded_number_of_times_then_the_run_is_incomplete(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    client = Client()
    pipeline, work = wire(store, config, monkeypatch, client)
    await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "incomplete"
    assert len(client.started) == 1 and len(client.sent) == 1 and "Host check-in" in client.sent[0]
    assert "## Your notes pack" in client.sent[0] and "progress: target 2" in client.sent[0]
    assert (work / "CLAUDE.md").read_text(encoding="utf-8").startswith("# TrajEvo author")
    assert (work / "AGENTS.md").is_file() and read_json(store.root / "outbox/s1/facts.json")["progress"].startswith("target 2")
    assert [m["kind"] for m in Thread(store.root, "s1").history()] == ["brief", "nudge"]


async def test_declared_done_stops_check_ins_and_no_message_reaches_a_running_author(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    client = Client(status="running")
    calls = []
    async def submit(scene, request):
        calls.append(request["task"])
        client.status = "idle"  # the author ends its turn once its submission is in
        (store.root / "work/s1/.trajevo/status.json").write_text(json.dumps({"status": "done", "note": "covered"}))
        return {"status": "rejected", "budget_counted": True, "task": "rev"}
    pipeline, work = wire(store, config, monkeypatch, client, submit)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    write_json(work / ".trajevo/requests/r1.json", {"task": "tasks/audit"})
    await asyncio.wait_for(pipeline.produce(), 5)
    assert calls == ["tasks/audit"] and store.data["status"] == "incomplete"
    (message,) = client.sent  # the report, delivered after the author went idle; no check-in follows
    assert "Evaluation report" in message and "`tasks/audit`" in message and "Host check-in" not in message
    assert store.data["actors"]["s1"]["declared"] == {"status": "done", "note": "covered"}


async def test_reaching_the_target_records_completion_without_an_extra_paid_turn(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    client = Client(status="running")
    async def submit(scene, request):
        client.status = "idle"
        return {"status": "accepted", "budget_counted": True}
    pipeline, work = wire(store, config, monkeypatch, client, submit)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    write_json(work / ".trajevo/requests/r1.json", {"task": "tasks/audit"})
    exported = {"n": 0}
    def export(store_, config_):
        summary = {"target_reached": exported["n"] > 0, "remaining_trajectories": 0 if exported["n"] else 2, "n_trajectories": exported["n"]}
        write_json(store.root / "export/summary.json", summary)
        return summary
    original = pipeline.record_job
    def record(request_id, job):
        exported["n"] = 2  # the real evaluation refreshes the export once the trajectory is accepted
        export(store, config)
        original(request_id, job)
    monkeypatch.setattr("trajevo.production.pipeline.export_run", export)
    monkeypatch.setattr(pipeline, "record_job", record)
    await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "completed" and client.stopped == 1
    assert all("Production finished" not in message for message in client.sent)
    assert [m["kind"] for m in thread.pending()] == ["report", "done"]


async def test_a_session_that_cannot_be_stopped_does_not_change_the_outcome(tmp_path, monkeypatch, capsys):
    store, config = production(tmp_path)
    class Unstoppable(Client):
        async def stop(self):
            raise RuntimeError("container is gone")
    pipeline, work = wire(store, config, monkeypatch, Unstoppable())
    await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "incomplete" and "container is gone" in capsys.readouterr().err


async def test_analysis_fixes_its_own_output_in_the_same_session_within_the_retry_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    for retries, expected in ((1, "prepared"), (0, None)):
        store, config = production(tmp_path / str(retries), analysis_retries=retries)
        store.data.pop("references")
        store.save()
        work = store.analysis_workspace
        client = Client()
        def write(valid):
            work.mkdir(parents=True, exist_ok=True)
            write_json(work / "prepared.json", {"scenes": [{"id": "s1", "title": "Orders", "prompt": "Audit orders"}] if valid else [],
                                                "references": {"status": "not_applicable", "reason": "business request"}})
            (work / "feedback.md").write_text("Order auditing")
        async def start(prompt):
            client.started.append(prompt)
            store.data["actors"]["analysis"]["session"] = "analysis"
            write(False)
            return True
        async def send(path):
            client.sent.append(path.read_text(encoding="utf-8"))
            write(True)
        client.start, client.send = start, send
        monkeypatch.setattr("trajevo.production.prepare.Paseo", lambda *args: client)
        monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)
        async def analysis(*args):
            pass
        if expected:
            assert await prepare(store, config, SimpleNamespace(analysis=analysis))
            assert store.data["status"] == expected and "no business scenes" in client.sent[0]
            assert (work / "CLAUDE.md").is_file()
        else:
            with pytest.raises(ConfigError, match="still invalid"):
                await prepare(store, config, SimpleNamespace(analysis=analysis))
            assert client.sent == []


async def test_an_author_waiting_for_the_operator_does_not_stop_running_evaluations(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    class Waiting(Client):
        async def poll(self):
            return {"status": "idle", "pending_permissions": ["question"], "last_error": None}
    client, evaluated = Waiting(), []
    async def submit(scene, request):
        await asyncio.sleep(0.05)  # several host loops pass while this evaluation runs
        evaluated.append(request["task"])
        return {"status": "rejected", "budget_counted": True}
    pipeline, work = wire(store, config, monkeypatch, client, submit)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    write_json(work / ".trajevo/requests/r1.json", {"task": "tasks/audit"})
    await asyncio.wait_for(pipeline.produce(), 5)
    assert evaluated == ["tasks/audit"] and store.data["status"] == "waiting_permission"
    assert store.data["actors"]["s1"]["waiting_permission"] and client.sent == []
    assert [m["kind"] for m in thread.pending()] == ["report"]  # delivered once the operator answers


def test_reports_explain_why_a_stage_was_not_graded():
    report = {"status": "infrastructure_error", "evaluation": {
        "nop": {"graded": False, "passed": False, "score": None, "problem": "reward-details.json reports an error"},
        "attempts": [{"graded": False, "exception": {"exception_type": "AgentSetupTimeoutError", "exception_message": "setup timed out"}}]}}
    body = report_body("s1/r1", "tasks/audit", report)
    assert "nop: failed (score None) — not graded: reward-details.json reports an error" in body
    assert "solver 001: not graded: AgentSetupTimeoutError: setup timed out" in body


async def test_messages_are_redacted_at_delivery_and_sent_to_a_recovered_session(tmp_path):
    thread, actor = Thread(tmp_path, "s1"), {"pending_start": "label"}
    thread.queue("user", user_body("the key is upstream-private-key"), 1)
    class Recovered(Client):
        async def start(self, prompt):
            self.started.append(prompt)
            return False  # the launch label found an existing session: this prompt was not sent
    client = Recovered()
    assert await deliver(thread, client, actor, tmp_path / "outbox", redact=lambda text: text.replace("upstream-private-key", "[redacted]"))
    (message,) = client.sent
    assert "[redacted]" in message and "upstream-private-key" not in message
    assert "upstream-private-key" not in (tmp_path / "outbox/inbox/00001.md").read_text(encoding="utf-8")


def test_an_interrupted_thread_line_never_swallows_the_next_event(tmp_path):
    thread = Thread(tmp_path, "s1")
    thread.queue("brief", "start", 1)
    with thread.path.open("ab") as fh:
        fh.write(b'{"op": "queue", "seq": 2, "kind": "rep')  # torn by a crash, no newline
    seq = thread.queue("user", user_body("still here"), 1)
    assert [m["body"][-10:] for m in thread.history()][-1] == "still here" and seq == 2


async def test_unrenderable_notes_fall_back_to_host_facts_and_reports_still_go_out(tmp_path, monkeypatch):
    from trajevo.agents import notes
    store, config = production(tmp_path)
    client = Client()
    pipeline, work = wire(store, config, monkeypatch, client)
    original = notes.render_pack
    def fragile(nodes, facts=None, others=None, **kwargs):
        if others is not None:
            raise KeyError("title")  # whatever an author's notes could break
        return original(nodes, facts)
    monkeypatch.setattr("trajevo.production.pipeline.notes.render_pack", fragile)
    await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "incomplete" and len(client.started) == 1
    assert "Host check-in" in client.sent[0] and "progress: target 2" in client.sent[0]


def call(root, actor_id, status, seq, **extra):
    """One model call as the gateway records it."""
    from trajevo.core.fsutil import append_jsonl
    append_jsonl(root / "private/records" / f"{actor_id}-author.jsonl",
                 [{"seq": seq, "protocol": "anthropic", "status": status, "error": None, "client_disconnected": False,
                   "request": {"messages": ["x" * 200_000]}, "response": {"message": None}, **extra}])


async def test_an_analysis_cut_off_by_a_model_error_is_resumed_without_using_its_fix_budget(tmp_path, monkeypatch):
    from types import SimpleNamespace
    for failures, expected in ((2, "prepared"), (4, "failed")):
        store, config = production(tmp_path / str(failures), analysis_retries=0)
        store.data.pop("references")
        store.save()
        work, client, calls = store.analysis_workspace, Client(), []
        def turn():
            # The harness gives up on a call the upstream refuses; the turn ends with nothing written.
            if len(calls) < failures:
                calls.append(400)
                call(store.root, "analysis", 400, len(calls), response={"message": None, "raw": '{"error":{"message":"reasoning_content must be passed back"}}'})
                return
            calls.append(200)
            call(store.root, "analysis", 200, len(calls))
            work.mkdir(parents=True, exist_ok=True)
            write_json(work / "prepared.json", {"scenes": [{"id": "s1", "title": "Orders", "prompt": "Audit orders"}],
                                                "references": {"status": "not_applicable", "reason": "business request"}})
            (work / "feedback.md").write_text("Order auditing")
        async def start(prompt):
            store.data["actors"]["analysis"]["session"] = "analysis"
            turn()
            return True
        async def send(path):
            client.sent.append(path.read_text(encoding="utf-8"))
            turn()
        client.start, client.send = start, send
        monkeypatch.setattr("trajevo.production.prepare.Paseo", lambda *args: client)
        monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)
        async def analysis(*args):
            pass
        if expected == "prepared":
            assert await prepare(store, config, SimpleNamespace(analysis=analysis))
            assert store.data["status"] == "prepared" and len(client.sent) == 2
            assert all("Interrupted by a model service error" in m and "reasoning_content must be passed back" in m for m in client.sent)
            assert "validations" not in store.data["actors"]["analysis"]
        else:
            with pytest.raises(RuntimeError, match="model calls failed 4 turns in a row"):
                await prepare(store, config, SimpleNamespace(analysis=analysis))
            assert len(client.sent) == 3 and "validations" not in store.data["actors"]["analysis"]


async def test_an_author_cut_off_by_a_model_error_is_resumed_not_checked_in_on(tmp_path, monkeypatch):
    store, config = production(tmp_path, author_nudges=0)
    client = Client()
    pipeline, work = wire(store, config, monkeypatch, client)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    call(store.root, "s1", 200, 0)
    call(store.root, "s1", 529, 1, response={"message": None, "error": {"type": "overloaded_error", "message": "Overloaded"}})
    call(store.root, "s1", 200, 2, protocol="probe")  # a start-up probe is not a model call
    await asyncio.wait_for(pipeline.produce(), 5)
    (message,) = client.sent  # resumed once; the same failure is not answered twice
    assert "Interrupted by a model service error" in message and "HTTP 529: Overloaded" in message
    assert [m["kind"] for m in thread.history()] == ["brief", "resume"]


def test_a_turn_stopped_on_purpose_or_ended_normally_is_not_a_failure(tmp_path):
    from trajevo.agents.threads import failed_call, resume_after_failure
    assert failed_call(tmp_path, "s1") is None
    call(tmp_path, "s1", 200, 0, client_disconnected=True)
    assert failed_call(tmp_path, "s1") is None
    call(tmp_path, "s1", 502, 1, error="ClientConnectorError: refused")
    actor = {"model_errors": 2}
    assert resume_after_failure(Thread(tmp_path, "s1"), tmp_path, "s1", actor) == "resumed" and actor["model_errors"] == 3
    call(tmp_path, "s1", 502, 2, error="again")
    assert resume_after_failure(Thread(tmp_path, "s1"), tmp_path, "s1", actor) == "exhausted"
    call(tmp_path, "s1", 200, 3)
    assert resume_after_failure(Thread(tmp_path, "s1"), tmp_path, "s1", actor) is None and "model_errors" not in actor


async def test_an_author_that_declared_itself_blocked_is_not_resumed(tmp_path, monkeypatch):
    store, config = production(tmp_path, author_nudges=0)
    client = Client()
    pipeline, work = wire(store, config, monkeypatch, client)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    write_json(work / ".trajevo/status.json", {"status": "blocked", "note": "which currency?"})
    call(store.root, "s1", 400, 0)
    await asyncio.wait_for(pipeline.produce(), 5)
    assert client.sent == [] and [m["kind"] for m in thread.history()] == ["brief"]


async def test_at_most_max_authors_run_and_a_finished_one_gives_its_place(tmp_path, monkeypatch):
    store, config = production(tmp_path, author_nudges=0)
    config.paseo.max_authors = 2
    store.data["scenes"] = [{"id": f"s{n}", "title": f"Scene {n}", "prompt": "Reconcile orders", "materials": []} for n in (1, 2, 3)]
    store.save()
    monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)
    pipeline = Pipeline(store, config)
    started, stopped, containers = [], [], []

    class Author(Client):
        def __init__(self, store_, config_, scene):
            super().__init__()
            self.scene, self.actor = scene, store.data["actors"][scene]
        async def start(self, prompt):
            started.append(self.scene)
            self.actor["session"] = f"session-{self.scene}"
            # Each author declares its scene done in its first turn.
            write_json(store.root / "work" / self.scene / ".trajevo/status.json", {"status": "done", "note": "covered"})
            return True
        async def stop(self):
            stopped.append(self.scene)
    async def ready(*args):
        return True
    async def author(scene, role):
        work = store.root / "work" / scene
        running = [name for name in containers if name not in stopped]
        assert len(running) < 2, "a third author container would start"
        containers.append(scene)
        return store.data["actors"].setdefault(scene, {"location": "container", "role": role, "workspace": str(work),
                                                       "url": "http://127.0.0.1:1", "handoff_complete": True})
    async def stop_author(scene):
        stopped.append(scene + " container")
        containers.remove(scene)
    monkeypatch.setattr("trajevo.production.pipeline.prepare", ready)
    monkeypatch.setattr("trajevo.production.pipeline.Paseo", Author)
    monkeypatch.setattr(pipeline.deployment, "gateway", ready)
    monkeypatch.setattr(pipeline.deployment, "author", author)
    monkeypatch.setattr(pipeline.deployment, "stop_author", stop_author)
    monkeypatch.setattr(pipeline.harbor, "preflight", ready)
    await asyncio.wait_for(pipeline.produce(), 5)
    assert started == ["s1", "s2", "s3"] and store.data["status"] == "incomplete"
    # s3 waited for a place: a finished author was stopped (session, then container) before it started.
    assert stopped[:2] == ["s1", "s1 container"]


async def test_each_author_has_its_own_evaluation_limit(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    config.harbor.concurrency = 1
    pipeline = Pipeline(store, config)
    running, peak = {}, {}
    async def evaluate(key, task, **kwargs):
        scene = key.split("-")[0]
        running[scene] = running.get(scene, 0) + 1
        peak[scene] = max(peak.get(scene, 0), running[scene])
        peak["all"] = max(peak.get("all", 0), sum(running.values()))
        await asyncio.sleep(0.02)
        running[scene] -= 1
        return {"accepted": False, "attempts": [], "oracle": {"graded": True, "passed": False}, "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    from test_production import task_at
    for scene in ("s1", "s2"):
        for name in ("one", "two"):
            task_at(store.root / "work" / scene / "tasks" / name)
    await asyncio.gather(*(pipeline.submit(scene, {"task": f"tasks/{name}"}) for scene in ("s1", "s2") for name in ("one", "two")))
    assert peak["s1"] == 1 and peak["s2"] == 1 and peak["all"] == 2  # one per author, both authors at once


def test_how_much_runs_at_once_may_change_when_continuing(tmp_path):
    store, config = production(tmp_path)
    store.check_config(config.model_copy(update={"paseo": config.paseo.model_copy(update={"max_authors": 8}),
                                                  "harbor": config.harbor.model_copy(update={"concurrency": 4})}))
    with pytest.raises(ConfigError, match="configuration changed"):
        store.check_config(config.model_copy(update={"harbor": config.harbor.model_copy(update={"attempts": 3})}))


async def test_an_author_that_answers_slowly_does_not_end_the_run(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    class Slow(Client):
        polls = 0
        async def poll(self):
            Slow.polls += 1
            if Slow.polls <= 3:  # a busy Docker engine: `docker exec` exceeds its timeout
                raise asyncio.TimeoutError()
            return await super().poll()
    client = Slow()
    pipeline, work = wire(store, config, monkeypatch, client)
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    thread = Thread(store.root, "s1")
    thread.mark([thread.queue("brief", "start", 1)], ".trajevo/inbox/00001.md", "sent")
    await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "incomplete" and Slow.polls > 3 and "slow_rounds" not in store.data["actors"]["s1"]
    assert "Host check-in" in client.sent[0]  # it went on as usual once the author answered


async def test_an_author_that_never_answers_still_ends_the_run(tmp_path, monkeypatch):
    store, config = production(tmp_path)
    class Silent(Client):
        async def poll(self):
            raise asyncio.TimeoutError()
    pipeline, work = wire(store, config, monkeypatch, Silent())
    store.data["actors"]["s1"] = {"location": "container", "role": "author", "workspace": str(work), "url": "u",
                                  "handoff_complete": True, "session": "session", "epoch": 1}
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(pipeline.produce(), 5)
    assert store.data["status"] == "interrupted"
