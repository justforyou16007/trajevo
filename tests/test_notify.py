"""Each run reports its events to the desk conversation that started it, from its own process."""
import os
import time

import pytest

from trajevo.core.config import load_config
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store
from trajevo.interfaces import runs
from trajevo.interfaces.notify import Notifier, acknowledge, journal


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "configs/local.yaml"
    path.parent.mkdir()
    path.write_text("endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n"
                    f"desk:\n  home: {(tmp_path / 'desk').as_posix()}\n", encoding="utf-8")
    return path


def owned_run(tmp_path, config, name="orders", agent="agent-a"):
    store = Store.create(tmp_path / "runs" / name, load_config(config), "Audit pending orders", None)
    store.data.update(scenes=[{"id": "s1", "title": "Order audit"}], desk={"agent": agent, "project": "prj_1"})
    store.save()
    return store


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
    store.data["status"] = "prepared"
    (event,) = notifier.scan()
    assert event[0] == "analysis_finished" and "Order audit" in event[1]
    assert notifier.scan() == []
    write_json(store.root / "private/access.json", {"author": "issued-gateway-token"})
    store.data["submissions"]["k1"] = {"scene": "s1", "task": "tasks/audit", "status": "rejected", "evaluation": {"nop": {"passed": True}}}
    store.data["actors"]["s1"] = {"declared": {"status": "blocked", "note": "may I print issued-gateway-token?"}}
    store.data.update(status="incomplete", target=1)
    kinds = dict(notifier.scan())
    assert set(kinds) == {"run_ended", "task_rejected", "author_question"}
    assert "nop passed" in kinds["task_rejected"] and "[redacted]" in kinds["author_question"]
    events = journal(store.root)
    assert [event["seq"] for event in events] == [1, 2, 3, 4] and {(event["run"], event["agent"]) for event in events} == {("orders", "agent-a")}
    assert "issued-gateway-token" not in (store.root / "events.jsonl").read_text(encoding="utf-8")
    again = Notifier(Store(store.root), load_config(config), Client())
    again.store.data["status"] = "producing"  # a later process compares with what the last one saw
    assert [kind for kind, _ in again.scan()] == []
    assert read_json(store.root / "private/desk-snapshot.json")["status"] == "producing"


async def test_notices_reach_the_conversation_only_when_it_can_take_them(tmp_path, config):
    store = owned_run(tmp_path, config)
    write_json(store.root / "private/access.json", {"author": "own-token"})
    other = owned_run(tmp_path, config, "other")
    write_json(other.root / "private/access.json", {"author": "other-run-token"})
    busy = Client("running")
    notifier = Notifier(store, load_config(config), busy)
    notifier.scan()
    store.data["status"] = "prepared"
    store.data["scenes"][0]["title"] = "copy other-run-token"  # the notice is redacted like every tool output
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
    assert "1 new event(s) for run `orders`" in message and "`events`" in message and "other-run-token" not in message
    assert notifier.unannounced() == []
    assert await notifier.deliver() == "running"  # just told: its turn has not been seen yet
    store.data["status"] = "incomplete"
    store.data["target"] = 1
    notifier.scan()
    acknowledge(store.root, "agent-a", journal(store.root)[-1]["seq"])  # it already read the event with `events`
    notifier.actor.pop("turn")
    notifier.client = idle = Client("idle")
    await notifier.deliver()
    assert idle.sent == [] and notifier.unannounced() == []


async def test_a_finished_run_is_freed_before_it_waits_to_tell_the_desk(tmp_path, config, monkeypatch):
    store = owned_run(tmp_path, config)
    monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", "123.5")
    write_json(store.root / "private/launch.json", {"pid": os.getpid(), "created": None, "running": True, "launched_at": "123.5",
                                                    "started_at": time.time()})
    assert runs.active(store)
    notifier = Notifier(store, load_config(config), Client("running"))
    notifier.scan()
    store.data["status"] = "prepared"
    store.save()
    runs.finish_launch(store)
    assert not runs.active(store)  # the desk may continue the run while this process still waits
    notifier.scan()  # the last change, recorded before the run was freed
    gone = Client("deleted")
    notifier.client = gone
    await notifier.finish(interval=0)  # the conversation is gone: nobody is left to tell
    assert gone.sent == [] and journal(store.root)[-1]["kind"] == "analysis_finished"
    write_json(store.root / "private/launch.json", {"pid": os.getpid(), "running": True, "launched_at": "999.0"})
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
            started.append(kwargs["env"])
            self.pid = os.getpid()
    monkeypatch.setattr("trajevo.interfaces.runs.subprocess.Popen", Child)
    runs.launch(store, config, owner={"agent": "agent-new", "project": "prj_1"})
    launched = Store(store.root)
    assert launched.data["desk"] == {"agent": "agent-new", "project": "prj_1"}
    state = read_json(store.root / "private/launch.json")
    assert state["running"] and state["launched_at"] == started[0]["TRAJEVO_LAUNCHED_AT"]
    assert "PASEO_AGENT_ID" not in started[0]


async def test_the_last_change_is_recorded_while_the_run_is_held(tmp_path, config, monkeypatch):
    from trajevo import cli
    store = owned_run(tmp_path, config)
    store.data["cwd"] = str(tmp_path)
    store.save()
    held = []
    async def analyse(current, config, pipeline):
        current.data["status"] = "prepared"
        current.save()
        return {"status": "prepared"}
    async def release(current):
        return None
    original = Notifier.scan
    def scan(self):
        held.append(runs.active(Store(store.root)))
        return original(self)
    monkeypatch.setattr(cli, "analyse", analyse)
    monkeypatch.setattr(cli, "release", release)
    monkeypatch.setattr(Notifier, "scan", scan)
    async def watch(self, interval=5):
        raise OSError("the disk is full")  # a failed watcher must not cost the cleanup or the last event
    monkeypatch.setattr(Notifier, "watch", watch)
    async def finish(self, interval=5):
        held.append("finish")
    monkeypatch.setattr(Notifier, "finish", finish)
    write_json(store.root / "private/desk-snapshot.json", {"status": "new", "tasks": {}, "blocked": {}})
    args = cli.parser().parse_args(["start", "--config", str(config), "--out", str(store.root)])
    await cli.dispatch(args)
    assert held == [True, "finish"]  # scanned under the run lock, then freed
    assert journal(store.root)[-1]["kind"] == "analysis_finished"


async def test_the_run_process_settles_before_it_waits_for_the_desk(tmp_path, config, monkeypatch):
    from trajevo import cli
    store = owned_run(tmp_path, config)
    monkeypatch.setenv("TRAJEVO_LAUNCHED_AT", "5.0")
    write_json(store.root / "private/launch.json", {"pid": os.getpid(), "running": True, "launched_at": "5.0"})
    seen = []
    async def work(*args):
        return {"status": "prepared"}
    async def finish(self, interval=5):
        seen.append(runs.active(Store(store.root)))
    monkeypatch.setattr(cli, "work", work)
    monkeypatch.setattr(Notifier, "finish", finish)
    args = cli.parser().parse_args(["start", "--config", str(config), "--out", str(store.root)])
    assert (await cli.dispatch(args))["status"] == "prepared"
    assert seen == [False]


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
    state = read_json(store.root / "private/launch.json")
    assert state["pid"] == os.getpid() and state["running"] is False and not runs.active(store)
