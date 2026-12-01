"""Each run reports its events to the desk conversation that started it, from its own process."""
import os
import time

import pytest

from trajevo.core.config import load_config
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store
from trajevo.interfaces import runs
from trajevo.interfaces.notify import Notifier, acknowledge, journal
from trajevo.production import ledger


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "configs/local.yaml"
    path.parent.mkdir()
    path.write_text("endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n"
                    f"desk:\n  home: {(tmp_path / 'desk').as_posix()}\n", encoding="utf-8")
    return path


def owned_run(tmp_path, config, name="orders", agent="agent-a"):
    store = Store.create(tmp_path / "runs" / name, load_config(config), "Audit pending orders")
    write_json(store.layout.directions, [{"id": "s1", "title": "Order audit", "brief": "b", "count": 5}])
    write_json(store.layout.target, {"target": 5})
    write_json(store.layout.references / "scope.json", {"status": "not_applicable", "reason": "test"})
    store.data.update(desk={"agent": agent, "project": "prj_1"})
    store.save()
    return store


def accept(store, number):
    store.save_submission(f"s1-t{number}", {"direction": "s1", "task": f"t{number}", "status": "accepted", "submitted_at": number})
    ledger.record(store, f"s1-t{number}", "submission", store.layout.submissions / f"s1-t{number}.json")


class Client:
    def __init__(self, status="idle", fail=None):
        self.status, self.sent, self.fail = status, [], fail
    async def poll(self):
        return {"status": self.status, "pending_permissions": [], "last_error": None}
    async def send(self, path):
        if self.fail:
            raise self.fail
        self.sent.append(path.read_text(encoding="utf-8"))


def test_run_changes_become_events_once_and_redacted(tmp_path, config):
    store = owned_run(tmp_path, config)
    notifier = Notifier(store, load_config(config), Client())
    assert notifier.scan() == []  # the first scan is the baseline, not news
    for number in range(1, 5):
        accept(store, number)
    assert notifier.scan() == []  # progress is told in steps
    accept(store, 5)
    kinds = dict(notifier.scan())
    assert set(kinds) == {"progress", "direction_done"} and "Read a few of the newest trajectories" in kinds["progress"]
    write_json(store.layout.access, {"producer": "issued-gateway-token"})
    store.data["assignments"]["s1-a001"] = {"id": "s1-a001", "direction": "s1", "kind": "fresh", "status": "blocked"}
    store.data["actors"]["s1-a001"] = {"declared": {"status": "blocked", "note": "may I print issued-gateway-token?"}}
    store.data["status"] = "incomplete"
    kinds = dict(notifier.scan())
    assert set(kinds) == {"run_ended", "assignment_blocked"} and "[redacted]" in kinds["assignment_blocked"]
    assert "trajevo tell orders s1-a001" in kinds["assignment_blocked"] and "Cause: s1-a001 is blocked" in kinds["run_ended"]
    events = journal(store.root)
    assert [event["seq"] for event in events] == [1, 2, 3, 4] and {(event["run"], event["agent"]) for event in events} == {("orders", "agent-a")}
    assert "issued-gateway-token" not in (store.layout.events).read_text(encoding="utf-8")
    again = Notifier(Store(store.root), load_config(config), Client())
    again.store.data["status"] = "producing"  # a later process compares with what the last one saw
    assert [kind for kind, _ in again.scan()] == []
    assert read_json(store.layout.desk_state / "snapshot.json")["status"] == "producing"


async def test_a_producing_run_sends_its_desk_a_report_every_interval(tmp_path, config):
    store = owned_run(tmp_path, config)
    store.data["status"] = "producing"
    notifier = Notifier(store, load_config(config), Client())
    store.set_load(load_config(config), producers=1)
    notifier.scan()  # the baseline
    store.save_submission("s1-t1", {"direction": "s1", "task": "t1", "track": "harness", "status": "accepted", "submitted_at": 1,
                                    "finished_at": time.time()})
    ledger.record(store, "s1-t1", "submission", store.layout.submissions / "s1-t1.json")
    store.save_submission("s1-t2", {"direction": "s1", "task": "t2", "status": "rejected", "finished_at": time.time(),
                                    "attempts": [{"graded": True, "passed": False}]})
    assert [kind for kind, _ in notifier.scan()] == []  # not due yet
    report = read_json(store.layout.desk_state / "report.json")
    write_json(store.layout.desk_state / "report.json", {**report, "at": report["at"] - 31 * 60})
    (kind, text), = notifier.scan()
    assert kind == "report" and "1/5 accepted tasks" in text and "- s1: 1/5 (cap 10); +1 -1; rejected for solver failed" in text
    assert "Places:" in text and "Machine:" in text and "trajevo load" in text
    assert "3 more assignments would start with more places" in text  # 4 tasks left, one place under the load
    assert "CPU" in text and "largest other programs by RAM" in text and "model calls in the interval: none" in text
    write_json(store.layout.usage, {"roles": {"producer": {"calls": 40, "errors": 4}}})
    report = read_json(store.layout.desk_state / "report.json")
    write_json(store.layout.desk_state / "report.json", {**report, "at": report["at"] - 31 * 60,
                                                          "calls": {"producer": {"calls": 10, "errors": 1}}})
    (kind, text), = notifier.scan()
    assert "model calls in the interval: producer 27/30 ok" in text


async def test_notices_reach_the_conversation_only_when_it_can_take_them(tmp_path, config):
    store = owned_run(tmp_path, config)
    write_json(store.layout.access, {"producer": "own-token"})
    other = owned_run(tmp_path, config, "other")
    write_json(other.layout.access, {"producer": "other-run-token"})
    busy = Client("running")
    notifier = Notifier(store, load_config(config), busy)
    notifier.scan()
    store.data["paused"] = {"s1": {"reason": "copy other-run-token"}}  # notices are redacted like everything shown
    notifier.scan()
    assert await notifier.deliver() == "running" and busy.sent == []
    notifier.client = Client("closed", fail=TimeoutError())  # cut off: nobody knows whether it arrived
    with pytest.raises(TimeoutError):
        await notifier.deliver()
    assert len(notifier.unannounced()) == 1  # so it is sent again rather than lost
    closed = Client("closed")  # Paseo wakes a closed conversation for a message
    notifier.client = closed
    await notifier.deliver()
    (message,) = closed.sent
    assert "1 new event(s) for run `orders`" in message and "trajevo events" in message and "other-run-token" not in message
    assert notifier.unannounced() == []
    assert await notifier.deliver() == "running"  # just told: its turn has not been seen yet
    store.data["status"] = "incomplete"
    notifier.scan()
    acknowledge(store.root, "agent-a", journal(store.root)[-1]["seq"])  # it already read the event with `trajevo events`
    notifier.actor.pop("turn")
    notifier.client = idle = Client("idle")
    await notifier.deliver()
    assert idle.sent == [] and notifier.unannounced() == []


async def test_a_finished_run_is_freed_before_it_waits_to_tell_the_desk(tmp_path, config, monkeypatch):
    store = owned_run(tmp_path, config)
    monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", "123.5")
    write_json(store.layout.launch, {"pid": os.getpid(), "created": None, "running": True, "launched_at": "123.5",
                                                    "started_at": time.time()})
    assert runs.active(store)
    notifier = Notifier(store, load_config(config), Client("running"))
    notifier.scan()
    store.data["status"] = "completed"
    store.save()
    runs.finish_launch(store)
    assert not runs.active(store)  # the desk may continue the run while this process still waits
    notifier.scan()  # the last change, recorded before the run was freed
    gone = Client("deleted")
    notifier.client = gone
    await notifier.finish(interval=0)  # the conversation is gone: nobody is left to tell
    assert gone.sent == [] and journal(store.root)[-1]["kind"] == "run_ended"
    write_json(store.layout.launch, {"pid": os.getpid(), "running": True, "launched_at": "999.0"})
    notifier.client = Client("running")
    await notifier.finish(interval=0)  # a later process for the same conversation took over and announces the rest
    assert notifier.unannounced()
    store.data["desk"]["agent"] = "agent-b"
    store.save()
    notifier.client = idle = Client("idle")
    await notifier.finish(interval=0)  # one for another conversation announces only its own events
    assert len(idle.sent) == 1 and notifier.unannounced() == []


def test_launching_for_a_conversation_records_it(tmp_path, config, monkeypatch):
    store = owned_run(tmp_path, config, agent="agent-old")
    store.data["cwd"] = str(tmp_path)
    store.save()
    started = []

    class Child:
        def __init__(self, argv, **kwargs):
            started.append((argv, kwargs["env"]))
            self.pid = os.getpid()
    monkeypatch.setattr("trajevo.interfaces.runs.subprocess.Popen", Child)
    runs.launch(store, config, owner={"agent": "agent-new", "project": "prj_1"})
    launched = Store(store.root)
    assert launched.data["desk"] == {"agent": "agent-new", "project": "prj_1"}
    state = read_json(store.layout.launch)
    argv, env = started[0]
    assert state["running"] and state["launched_at"] == env["TRAJEVO_LAUNCHED_AT"] and argv[-2:] == ["supervise", "orders"]
    assert "PASEO_AGENT_ID" not in env


async def test_the_supervisor_records_the_last_change_while_it_holds_the_run(tmp_path, config, monkeypatch):
    from trajevo import cli
    from trajevo.production import supervisor as supervisor_module
    store = owned_run(tmp_path, config)
    held = []

    async def produce(self):
        self.store.data["status"] = "completed"
        self.store.save()
        return {"n_trajectories": 0}

    original = Notifier.scan
    def scan(self):
        held.append(runs.active(Store(store.root)))
        return original(self)
    async def watch(self, interval=5):
        raise OSError("the disk is full")  # a failed watcher must not cost the cleanup or the last event
    async def finish(self, interval=5):
        held.append("finish")
    async def release(current, terminate_evaluations=False):
        return 0
    monkeypatch.setattr(supervisor_module.Supervisor, "run", produce)
    monkeypatch.setattr(Notifier, "scan", scan)
    monkeypatch.setattr(Notifier, "watch", watch)
    monkeypatch.setattr(Notifier, "finish", finish)
    monkeypatch.setattr("trajevo.agents.deployment.stop", release)
    write_json(store.layout.desk_state / "snapshot.json", {"status": "producing", "progress": {}, "counts": {}, "blocked": {}, "failed": {}, "unscored": 0})
    args = cli.parser().parse_args(["--config", str(config), "--project", str(tmp_path), "supervise", "orders"])
    assert (await cli.dispatch(args))["status"] == "completed"
    assert held == [True, "finish"]  # scanned under the run lock, then freed
    assert journal(store.root)[-1]["kind"] == "run_ended"


def test_a_process_that_finishes_at_once_still_frees_its_run(tmp_path, config, monkeypatch):
    store = owned_run(tmp_path, config)
    store.data["cwd"] = str(tmp_path)
    store.save()

    class Child:
        """Finishes its work before the launcher has even recorded its process id."""
        def __init__(self, argv, env, **kwargs):
            monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", env["TRAJEVO_LAUNCHED_AT"])
            runs.finish_launch(Store(store.root))
            self.pid = os.getpid()
    monkeypatch.setattr("trajevo.interfaces.runs.subprocess.Popen", Child)
    runs.launch(store, config)
    state = read_json(store.layout.launch)
    assert state["pid"] == os.getpid() and state["running"] is False and not runs.active(store)


def test_run_ended_suppresses_redundant_progress_milestone(tmp_path, config):
    from trajevo.interfaces.notify import changes
    store = owned_run(tmp_path, config)
    before = {"status": "producing", "progress": {"a": 4}, "counts": {"a": 5}, "target": 5, "blocked": {}, "failed": {}, "unscored": 0}
    after = {"status": "completed", "progress": {"a": 5}, "counts": {"a": 5}, "target": 5, "blocked": {}, "failed": {}, "unscored": 0}
    events = [kind for kind, _ in changes(store, before, after)]
    assert "run_ended" in events and "progress" not in events
