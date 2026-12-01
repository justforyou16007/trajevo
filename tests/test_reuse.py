"""Library tasks tried again as they are (`reuse` in a direction): planned, handed in by the
supervisor without a producer, judged like any task, counted, and never added to the library twice."""
import pytest

from conftest import config, run_at
from test_submit import FAIL, PASS, Fake, workspace
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.production import assignments, reuse
from trajevo.production.directions import validate
from trajevo.production.library import Library
from trajevo.production.submit import Submission


async def library_with_one_task(tmp_path, monkeypatch):
    """A project whose library holds one accepted harness task (run `first`, direction ops)."""
    earlier = run_at(tmp_path, name="first")
    sub = Submission(earlier, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub.submit("ops", workspace(earlier) / "tasks/clear-duplicates")
    assert report["status"] == "accepted"
    library = Library(tmp_path)
    library.add(earlier.root)
    return library, f"task:{report['key']}", "world:first--ops"


async def test_a_reused_world_stands_for_its_tasks_and_a_task_is_reused_once(tmp_path, monkeypatch):
    library, task, world = await library_with_one_task(tmp_path, monkeypatch)
    plan = validate([{"id": "ops", "brief": "Ledger work", "count": 1, "reuse": [world]}], library)
    assert plan[0]["reuse"] == [task]
    with pytest.raises(ConfigError, match="reused by another direction"):
        validate([{"id": "a", "brief": "x", "count": 1, "reuse": [task]}, {"id": "b", "brief": "y", "count": 1, "reuse": [world]}], library)
    with pytest.raises(ConfigError, match="reuse names library tasks"):
        validate([{"id": "a", "brief": "x", "count": 1, "reuse": ["ops-clear"]}], library)
    with pytest.raises(ConfigError, match="no task:missing"):
        validate([{"id": "a", "brief": "x", "count": 1, "reuse": ["task:missing"]}], library)


async def test_a_reused_task_is_judged_like_any_counted_and_kept_out_of_the_library(tmp_path, monkeypatch):
    library, task, _ = await library_with_one_task(tmp_path, monkeypatch)
    cfg = config(harness={"attempts": 2})
    store = run_at(tmp_path, cfg, name="second", directions=[{"id": "ops", "title": "Ops", "brief": "Ledger work",
                                                             "count": 1, "reuse": [task]}])
    assert reuse.pending(store, "ops") == 1 and assignments.plan_next(store, cfg, free=4) == []  # its place is held
    assert reuse.due(store) == ([("ops", task)], [], 0)
    monkeypatch.setattr("trajevo.production.submit.Submission.gateway", lambda self: none())
    monkeypatch.setattr("trajevo.harness.trial.Trials.tools", lambda self, environment, data: tools())
    key = await reuse.hand_in(store, cfg, "ops", task)
    assert store.data["reuse"][task] == {"direction": "ops", "name": "clear-duplicates", "key": key, "status": "handed"}
    sub = Submission(store, cfg)
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS, "solver-002": PASS})
    report = await sub.resume(key)
    # Its own library copy is not a repeat; the review, the reference, doing nothing and two tries are bought.
    assert report["status"] == "accepted" and report["reused"] == task and report["siblings"]["passed"]
    assert sorted(fake.bought) == ["nop", "oracle", "review", "solver-001", "solver-002"]
    assert reuse.progress(store, "ops") == {"named": 1, "accepted": 1, "rejected": 0, "refused": 0, "waiting": 0, "reasons": ""}
    assert len(assignments.made(store, assignments.pool(store)["ops"])) == 1 and reuse.due(store) == ([], [], 0)
    before = len(library.items("task"))
    library.add(store.root)
    assert len(library.items("task")) == before  # it is the earlier run's task, already kept


async def test_a_reused_task_that_cannot_be_handed_in_is_refused_and_frees_its_place(tmp_path, monkeypatch):
    library, task, _ = await library_with_one_task(tmp_path, monkeypatch)
    cfg = config()
    store = run_at(tmp_path, cfg, name="second", directions=[{"id": "ops", "title": "Ops", "brief": "Ledger work",
                                                             "count": 1, "reuse": [task]}])
    item = library.item(task)
    write_json(library.root / "environments" / item["environment"][:16] / "environment.json", {"servers": "broken"})
    monkeypatch.setattr("trajevo.production.submit.Submission.gateway", lambda self: none())
    with pytest.raises(ConfigError):
        await reuse.hand_in(store, cfg, "ops", task)
    assert store.data["reuse"][task]["status"] == "refused" and reuse.pending(store, "ops") == 0
    assert reuse.progress(store, "ops")["refused"] == 1 and reuse.due(store) == ([], [], 0)


async def test_the_supervisor_hands_reused_tasks_in_up_to_the_trial_places(tmp_path, monkeypatch):
    from test_supervisor import wired
    names = [f"task:t{i}" for i in range(5)]
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 5,
                                                     "reuse": names}], seed=False)
    sup.env["TRAJEVO_CONFIG"] = str(tmp_path / "config.yaml")
    store.set_load(cfg, producers=0, trials=2)
    spawned, alive, handing = [], set(), set()

    def start(store_, direction, ident, *a):  # the hand-in runs in a process of its own
        reuse.state(store_)[ident] = {"direction": direction, "name": ident[5:], "status": "handing"}
        handing.add(ident)

    def done(ident):  # its process handed it in, left its result and started its evaluation
        write_json(reuse.result_path(store, ident), {"direction": "ops", "name": ident[5:], "key": f"k-{ident[5:]}", "status": "handed"})
        handing.discard(ident)
        spawned.append(f"k-{ident[5:]}")
        alive.add(f"k-{ident[5:]}")

    monkeypatch.setattr(reuse, "start", start)
    monkeypatch.setattr(reuse, "hand_in_alive", lambda store_, ident: ident in handing)
    monkeypatch.setattr("trajevo.production.submit.spawn", lambda store_, key, *a: spawned.append(key) or alive.add(key))
    monkeypatch.setattr(reuse, "evaluator_alive", lambda store_, key: key in alive)
    assert await sup.fill() == 2 and handing == {"task:t0", "task:t1"}
    assert await sup.fill() == 0  # both places are taken while they are handed in
    done("task:t0")
    done("task:t1")
    assert await sup.fill() == 0 and store.data["reuse"]["task:t0"]["key"] == "k-t0"  # their evaluations hold the places
    alive.discard("k-t0")  # its evaluator died without a verdict: evaluated again, then the next one
    store.set_load(cfg, trials=3)
    assert await sup.fill() == 2 and spawned[2:] == ["k-t0"] and handing == {"task:t2"} and store.data["reuse"]["task:t0"]["unscored"] == 1
    handing.discard("task:t2")  # its process ended without a result (the machine failed): handed in again
    alive.discard("k-t0")
    assert await sup.fill() == 2 and handing == {"task:t2", "task:t3"}  # t0 waits before it is evaluated again
    assert store.assignments() == {}  # no producer is started for what reuse will make


async def test_a_hand_in_process_leaves_its_result_for_the_supervisor(tmp_path, monkeypatch):
    library, task, _ = await library_with_one_task(tmp_path, monkeypatch)
    cfg = config()
    store = run_at(tmp_path, cfg, name="second", directions=[{"id": "ops", "title": "Ops", "brief": "b", "count": 1, "reuse": [task]}])
    monkeypatch.setattr("trajevo.production.submit.Submission.gateway", lambda self: none())
    monkeypatch.setattr("trajevo.harness.trial.Trials.tools", lambda self, environment, data: tools())
    spawned = []
    monkeypatch.setattr("trajevo.production.submit.spawn", lambda store_, key, *a: spawned.append(key))
    reuse.state(store)[task] = {"direction": "ops", "name": "clear-duplicates", "status": "handing"}
    store.save()
    entry = await reuse.run_job(store, cfg, "ops", task, "clear-duplicates", tmp_path / "c.yaml", tmp_path)
    assert entry["status"] == "handed" and spawned == [entry["key"]]
    supervisor_view = type(store)(store.root)  # the run's state is the supervisor's: the process wrote none
    assert supervisor_view.data["reuse"][task]["status"] == "handing" and reuse.outcome(supervisor_view, task) == "evaluating"
    monkeypatch.setattr(reuse, "hand_in_alive", lambda store_, ident: False)
    assert reuse.merge(supervisor_view) == [f"Reused {task} handed in as {entry['key']}"]
    assert supervisor_view.data["reuse"][task] == entry


async def none():
    return None


async def tools():
    from test_submit import TOOLS
    return TOOLS


def test_a_reused_task_never_takes_the_name_of_a_task_made_here(tmp_path):
    from trajevo.core.fsutil import write_json as save
    store = run_at(tmp_path)
    save(store.layout.private / "names/ops/refund.json", {"assignment": "ops-a001"})
    assert reuse.name_of(store, "ops", "task:ops-refund-0123456789abcdef", {"task": "refund"}) == "refund-01234567"
    assert reuse.name_of(store, "ops", "task:ops-other-0123456789abcdef", {"task": "other"}) == "other"


def test_an_evaluation_without_a_verdict_is_tried_again_ever_less_often(tmp_path, monkeypatch):
    store = run_at(tmp_path, directions=[{"id": "ops", "title": "Ops", "brief": "b", "count": 1, "reuse": ["task:t"]}])
    reuse.state(store)["task:t"] = {"direction": "ops", "name": "t", "key": "k", "status": "handed"}
    monkeypatch.setattr(reuse, "evaluator_alive", lambda store_, key: False)
    assert reuse.due(store, now=0) == ([], ["k"], 0)
    for wait in (600, 1200, 2400, 3600, 3600):
        reuse.unscored(store, "k", now=0)
        assert reuse.due(store, now=wait - 1)[1] == [] and reuse.due(store, now=wait)[1] == ["k"]
    assert reuse.outcome(store, "task:t") == "evaluating" and reuse.pending(store, "ops") == 1  # never given up


async def test_docker_not_answering_is_no_reason_to_refuse_a_reused_task(tmp_path, monkeypatch):
    from trajevo.agents.deployment import DockerUnavailable
    library, task, _ = await library_with_one_task(tmp_path, monkeypatch)
    store = run_at(tmp_path, config(), name="second", directions=[{"id": "ops", "title": "Ops", "brief": "b", "count": 1, "reuse": [task]}])

    async def down(self):
        raise DockerUnavailable("Docker engine is unavailable or did not respond within 20s")

    monkeypatch.setattr("trajevo.production.submit.Submission.gateway", down)
    with pytest.raises(RuntimeError, match="Docker engine"):
        await reuse.hand_in(store, config(), "ops", task)
    assert task not in store.data.get("reuse", {}) and reuse.due(store)[0] == [("ops", task)]  # tried again next round
