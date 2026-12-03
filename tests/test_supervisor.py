"""The supervisor: assignments up to the load, each a session that ends when its task is accepted
or its time is up. Most tests start from a direction with one accepted parent, so its assignments
derive from it."""
import asyncio
import time

from conftest import config, run_at
from test_assignments import accept
from trajevo.agents.threads import Thread
from trajevo.core.fsutil import write_json
from trajevo.interfaces import runs
from trajevo.production import supervisor as supervisor_module
from trajevo.production.supervisor import Supervisor


class Session:
    """A session stand-in: idle unless told otherwise; records what it is sent."""
    sessions: dict = {}
    live = False

    def __init__(self, store, cfg, actor_id):
        self.actor = store.data["actors"][actor_id]
        self.name, self.status, self.sent, self.stopped = actor_id, "idle", [], 0
        Session.sessions.setdefault(actor_id, self)

    def agent_path(self, path):
        return str(path)

    async def poll(self):
        return {"status": Session.sessions[self.name].status, "pending_permissions": [], "last_error": None}

    async def start(self, prompt):
        self.actor["session"] = f"session-{self.name}"
        Session.sessions[self.name].sent.append(prompt)
        return True

    async def send(self, path):
        Session.sessions[self.name].sent.append(path.read_text(encoding="utf-8"))

    async def stop(self):
        Session.sessions[self.name].stopped += 1


def wired(tmp_path, monkeypatch, directions, seed=True, **overrides):
    cfg = config(sessions={"poll_s": 0.001}, budget={"author_nudges": 1, **overrides.pop("budget", {})}, **overrides)
    store = run_at(tmp_path, cfg, directions=directions)
    if seed:
        accept(store, directions[0]["id"], "seed", at=0.5)
    Session.sessions = {}
    monkeypatch.setattr("trajevo.agents.threads.TURN_START_GRACE_S", 0)

    async def host_session(deployment, actor_id, role, skills, log_id, work, title, env):
        work.mkdir(parents=True, exist_ok=True)
        actor = store.data["actors"].setdefault(actor_id, {})
        actor.update(role=role, workspace=str(work), url="http://127.0.0.1:1", title=title, env=env)
        return actor

    async def nothing(*args):
        return None

    monkeypatch.setattr(supervisor_module, "host_session", host_session)
    monkeypatch.setattr(supervisor_module, "LocalSession", Session)
    sup = Supervisor(store, cfg, '"python" -m trajevo.cli', {"TRAJEVO_PROJECT": "p"})
    monkeypatch.setattr(sup.deployment, "gateway", nothing)
    monkeypatch.setattr(supervisor_module, "export_run", lambda *args, **kwargs: {"n_trajectories": 0})
    return store, cfg, sup


ONE = [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 3}]


async def test_assignments_start_up_to_the_load_each_in_its_own_workspace(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=2)
    assert await sup.fill() == 2
    assert sorted(store.assignments()) == ["ops-a001", "ops-a002"]
    work = store.assignment_dir("ops-a001")
    page = (work / "assignment.md").read_text(encoding="utf-8")
    assert "Ledger work" in page and "claim" in page and (work / "CLAUDE.md").is_file()
    assert "`reasoning_effort` (task.json) takes the levels this run's model has: `low`, `high`, `max`" in page
    assert store.data["actors"]["ops-a001"]["env"]["TRAJEVO_ASSIGNMENT"] == "ops-a001"
    assert store.data["actors"]["ops-a001"]["offline"] and "TrajEvo deriver" in (work / "CLAUDE.md").read_text(encoding="utf-8")
    await sup.tend()
    assert "assignment.md" in next((store.layout.outbox / "ops-a001/inbox").glob("*.md")).read_text(encoding="utf-8")
    assert await sup.fill() == 0  # both places are taken


async def test_a_direction_starts_with_one_build_assignment_online(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, seed=False)
    store.set_load(cfg, producers=4)
    assert await sup.fill() == 1
    item = store.assignments()["ops-a001"]
    work = store.assignment_dir("ops-a001")
    assert item["kind"] == "build" and not store.data["actors"]["ops-a001"]["offline"]
    assert "TrajEvo builder" in (work / "CLAUDE.md").read_text(encoding="utf-8")
    page = (work / "assignment.md").read_text(encoding="utf-8")
    assert "Inputs it names" in page and "summary.md" in page and "no world yet" in page


async def test_an_accepted_task_ends_its_assignment_and_becomes_a_parent(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    accept(store, "ops", "clear-dupes", assignment="ops-a001")
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "accepted"
    assert Session.sessions["ops-a001"].stopped == 1 and "was accepted" in Session.sessions["ops-a001"].sent[-1]
    # Balanced fan-out prefers depth-0 `seed` (0 + 1 = 1) over depth-1 `clear-dupes` (1 + 0 = 1)
    # on tie (depth 0 < 1) for the 2nd child, then picks `clear-dupes` once `seed` has 2 children.
    await sup.fill()
    nxt = store.assignments()["ops-a002"]
    assert nxt["kind"] == "derive" and nxt["parent_task"] == "seed"
    store.assignments()["ops-a002"]["status"] = "accepted"
    await sup.fill()
    third = store.assignments()["ops-a003"]
    assert third["kind"] == "derive" and third["parent_task"] == "clear-dupes"
    assert (store.assignment_dir("ops-a003") / "tasks/clear-dupes-a003/instruction.md").is_file()


async def test_the_deadline_warns_then_ends_the_session(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"grace_minutes": 1})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    item = store.assignments()["ops-a001"]
    Session.sessions["ops-a001"].status, Session.sessions["ops-a001"].live = "running", True  # at work: no idle check-ins
    item["deadline"] = time.time() - 10
    await sup.tend()
    assert "run very long" in Session.sessions["ops-a001"].sent[-1]
    item["deadline"] = time.time() - 600
    await sup.tend()
    assert item["status"] == "running"  # the grace runs from the warning, not from the backstop
    item["warned_at"] -= 120
    await sup.tend()
    assert item["status"] == "unfinished" and "backstop" in item["note"] and Session.sessions["ops-a001"].stopped == 1


async def test_a_blocked_assignment_gives_its_place_up_and_a_desk_answer_resumes_it(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    write_json(store.assignment_dir("ops-a001") / ".trajevo/status.json", {"status": "blocked", "note": "Which bank?"})
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "blocked"
    assert await sup.fill() == 1  # another assignment takes the place meanwhile
    store.assignments()["ops-a002"]["status"] = "unfinished"  # and its place is free again
    runs.tell(store, "ops-a001", "A retail bank.")
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "running" and "A retail bank." in Session.sessions["ops-a001"].sent[-1]


async def test_a_task_the_model_found_easy_leaves_its_assignment_at_work(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    Session.sessions["ops-a001"].status = "running"  # at work on a harder version
    accept(store, "ops", "clear-dupes", assignment="ops-a001", at=2, uncounted="the model passed 4 of 4 tries")
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "running" and sup.progress()["ops"] == 1  # the parent it derived from
    accept(store, "ops", "clear-dupes", assignment="ops-a001", at=3)  # a harder revision, counted, replaces it
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "accepted" and sup.progress()["ops"] == 2


async def test_desk_guidance_reaches_running_assignments_and_later_ones(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    assert runs.tell(store, "ops", "Use refunds above 500 only.") == ["ops-a001"]
    await sup.tend()
    assert "refunds above 500" in Session.sessions["ops-a001"].sent[-1]
    assert "refunds above 500" in (store.workspace("ops") / "guidance.md").read_text(encoding="utf-8")


async def test_failing_derivations_bring_a_build_and_failing_builds_pause_the_direction(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, budget={"author_nudges": 1, "unfinished_assignments": 2})
    store.set_load(cfg, producers=1)
    await asyncio.wait_for(sup.run(), 60)
    assert store.data["status"] == "incomplete"
    ended = [item for item in store.assignments().values() if item["status"] == "unfinished"]
    assert [item["kind"] for item in ended] == ["derive"] * 3 + ["build"] * 2  # saturated after 3, paused after 2 builds
    assert "ops" in store.data["saturated"] and "ops" in store.data["paused"]
    assert all("You are idle" in "\n".join(Session.sessions[item["id"]].sent) for item in ended)


async def test_the_run_completes_when_every_direction_has_its_tasks(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "b", "count": 1}], seed=False)
    accept(store, "ops", "t1")
    await asyncio.wait_for(sup.run(), 60)
    assert store.data["status"] == "completed" and store.assignments() == {}
    assert len(list((tmp_path / ".trajevo/library/tasks").iterdir())) == 1  # kept for later runs


async def test_assignments_left_when_the_run_completes_are_cancelled_not_stopped(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "b", "count": 2}])
    store.set_load(cfg, producers=1)
    await sup.fill()
    accept(store, "ops", "t2", at=2)
    await asyncio.wait_for(sup.run(), 60)
    item = store.assignments()["ops-a001"]
    assert store.data["status"] == "completed" and item["status"] == "cancelled" and "stopped_at" not in item


async def test_continuing_gives_stopped_time_back_and_resumes_failed_sessions(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    item = store.assignments()["ops-a001"]
    deadline = item["deadline"]
    item["stopped_at"] = time.time() - 600
    store.data["actors"]["ops-a001"].update(model_errors=3, failed="its model calls failed", nudges=1)
    fresh = Supervisor(store, cfg, '"python" -m trajevo.cli', {"TRAJEVO_PROJECT": "p"})
    fresh.adopt()
    assert item["deadline"] > deadline + 590 and "failed" not in store.data["actors"]["ops-a001"]
    assert "ops-a001" in fresh.clients


async def test_only_its_direction_hears_a_message_to_an_assignment(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    await sup.fill()
    runs.tell(store, "ops-a002", "Only for you.")
    assert [m["body"] for m in Thread(store.root, "ops-a002").pending() if m["kind"] == "user"]
    assert not [m for m in Thread(store.root, "ops-a001").pending() if m["kind"] == "user"]


async def test_an_answered_blocked_assignment_waits_for_a_free_place(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    write_json(store.assignment_dir("ops-a001") / ".trajevo/status.json", {"status": "blocked", "note": "Which bank?"})
    await sup.tend()
    await sup.fill()  # ops-a002 takes the place
    runs.tell(store, "ops-a001", "A retail bank.")
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "blocked"  # no place: it waits, answered
    store.assignments()["ops-a002"]["status"] = "unfinished"
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "running"


async def test_an_answer_that_came_first_clears_the_block(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    write_json(store.assignment_dir("ops-a001") / ".trajevo/status.json", {"status": "blocked", "note": "Which bank?"})
    runs.tell(store, "ops-a001", "A retail bank.")
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "running"
    assert not (store.assignment_dir("ops-a001") / ".trajevo/status.json").exists()


async def test_a_session_that_stops_answering_ends_its_assignment_only(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=2)
    await sup.fill()
    await sup.tend()

    async def silent():
        raise RuntimeError("inspect failed")

    monkeypatch.setattr(Session.sessions["ops-a001"], "poll", silent)
    store.data["actors"]["ops-a001"]["slow_rounds"] = 9
    Session.sessions["ops-a002"].status = "running"
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "cancelled" and store.assignments()["ops-a002"]["status"] == "running"


async def test_a_launch_that_fails_is_cancelled_and_its_place_offered_again(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=2)
    real = supervisor_module.host_session

    async def flaky(*args):
        raise supervisor_module.ConfigError("claude not found")

    monkeypatch.setattr(supervisor_module, "host_session", flaky)
    assert await sup.fill() == 0
    assert store.assignments()["ops-a001"]["status"] == "cancelled" and "ops-a002" not in store.assignments()
    monkeypatch.setattr(supervisor_module, "host_session", real)
    assert await sup.fill() == 2 and planner_paused(store, cfg) is None


async def test_continuing_starts_a_session_a_crash_left_unstarted(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.launch({"id": "ops-a001", "direction": "ops", "kind": "build", "parent": None,
                      "status": "new", "created_at": time.time(), "minutes": 90})
    fresh = Supervisor(store, cfg, '"python" -m trajevo.cli', {"TRAJEVO_PROJECT": "p"})
    fresh.adopt()
    assert store.assignments()["ops-a001"]["status"] == "running"
    await fresh.tend()
    assert store.data["actors"]["ops-a001"]["session"] == "session-ops-a001"


def planner_paused(store, cfg):
    from trajevo.production.assignments import paused
    return paused(store, cfg, "ops")


async def test_a_turn_that_crashed_is_resumed_once_and_then_given_up(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    client = Session.sessions["ops-a001"]
    for turn in range(1, 5):
        client.status = "error"

        async def crashed(turn=turn):
            return {"status": "error", "pending_permissions": [], "last_error": "killed", "turn": turn}

        monkeypatch.setattr(client, "poll", crashed)
        await sup.tend()
    assert "Your last turn was cut off (killed)" in "\n".join(client.sent)
    item = store.assignments()["ops-a001"]
    assert item["status"] == "cancelled" and "failed several" in store.data["actors"]["ops-a001"]["failed"]
    assert planner_paused(store, cfg) is None  # a failing service does not count against the direction


async def test_when_most_sessions_fail_at_once_they_wait_for_the_service(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 9}])
    store.set_load(cfg, producers=3)
    await sup.fill()
    await sup.tend()
    names = sorted(store.assignments())
    assert len(names) == 3
    turn = {"n": 0, "status": "error"}

    async def poll(self):
        return {"status": turn["status"], "pending_permissions": [], "last_error": "upstream 400", "turn": turn["n"]}

    monkeypatch.setattr(Session, "poll", poll)
    for n in range(1, 6):  # every session's turns fail, again and again
        turn["n"] = n
        await sup.tend()
    items = store.assignments()
    assert all(items[name]["status"] == "blocked" and items[name].get("outage") for name in names)
    assert store.data["outage"] and await sup.fill() == 0  # no new session while the service is down
    store.data["outage"]["probe_at"] = 0  # time to try one again
    turn["status"] = "idle"
    await sup.tend()
    running = [name for name in names if store.assignments()[name]["status"] == "running"]
    assert len(running) == 1 and "model service failed for a while" in "\n".join(Session.sessions[running[0]].sent)
    await sup.tend()  # its turn ended well: the service answers, and the others go on
    turn["status"] = "running"
    await sup.tend()
    found = {name: (store.assignments()[name]["status"], store.assignments()[name].get("note")) for name in names}
    assert "outage" not in store.data and all(status == "running" for status, _ in found.values()), found


async def test_sessions_waiting_for_the_service_are_cancelled_when_it_stays_down(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=2)
    await sup.fill()
    await sup.tend()
    for name, item in store.assignments().items():
        item.update(status="blocked", blocked_at=time.time(), outage=True)
    store.data["outage"] = {"since": time.time() - supervisor_module.OUTAGE_GIVE_UP_S, "probe_at": time.time() + 600}
    await sup.tend()
    assert all(item["status"] == "cancelled" for item in store.assignments().values())
    assert "outage" not in store.data  # none waits any more: new assignments try again


async def test_a_session_that_will_not_stop_keeps_its_place(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"grace_minutes": 0})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()

    async def stuck():
        raise RuntimeError("did not stop")

    monkeypatch.setattr(Session.sessions["ops-a001"], "stop", stuck)
    store.assignments()["ops-a001"]["deadline"] = time.time() - 5
    await sup.tend()  # warned
    await sup.tend()  # its grace of 0 is over: it is ended, but will not stop
    item = store.assignments()["ops-a001"]
    assert item["status"] == "running" and item["ending"]["status"] == "unfinished" and await sup.fill() == 0

    async def stopped():
        return None

    monkeypatch.setattr(Session.sessions["ops-a001"], "stop", stopped)
    await sup.tend()
    assert item["status"] == "unfinished" and "ending" not in item


def rejected(store, number, assignment="ops-a001", **fields):
    store.save_submission(f"ops-x-{number}", {"direction": "ops", "task": "x", "track": "harness", "status": "rejected",
                                              "assignment": assignment, "submitted_at": time.time() + number, **fields})


async def test_an_assignment_ends_when_its_revisions_are_used_up(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"max_revisions": 2, "extra_revisions": 0})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    for number in (1, 2):
        rejected(store, number)
        await sup.tend()
    item = store.assignments()["ops-a001"]
    assert item["status"] == "unfinished" and "2 revisions" in item["note"]
    assert "were evaluated" in Session.sessions["ops-a001"].sent[-1]


async def test_used_up_revisions_wait_for_the_desk_which_may_grant_one_more(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"max_revisions": 1, "extra_revisions": 1})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    rejected(store, 1)
    await sup.tend()
    item = store.assignments()["ops-a001"]
    assert item["status"] == "blocked" and item["deciding"]["default"] == "end" and Session.sessions["ops-a001"].stopped == 1
    assert await sup.fill() == 1  # its place goes to other work meanwhile
    store.assignments()["ops-a002"]["status"] = "unfinished"
    runs.tell(store, "ops-a001", "Shorten the request and submit again.")
    await sup.tend()
    assert item["status"] == "running" and item["granted"] == 1 and "deciding" not in item
    assert "Shorten the request" in Session.sessions["ops-a001"].sent[-1]
    rejected(store, 2)
    await sup.tend()  # nothing more to grant
    assert item["status"] == "unfinished" and "2 revisions" in item["note"]


async def test_without_a_decision_a_near_miss_goes_on_and_the_rest_end(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"max_revisions": 1, "decide_minutes": 1})
    store.set_load(cfg, producers=2)
    await sup.fill()
    await sup.tend()
    rejected(store, 1, "ops-a001", attempts=[{"passed": False, "rewards": {"partial_credit": 0.9}}])
    rejected(store, 2, "ops-a002", review={"graded": True, "passed": False, "failed": [{"criterion": "behavior_in_tests"}]})
    await sup.tend()
    close, far = store.assignments()["ops-a001"], store.assignments()["ops-a002"]
    assert close["deciding"]["near_miss"] and close["deciding"]["default"] == "one more revision"
    assert far["deciding"]["default"] == "end"
    for item in (close, far):
        item["deciding"]["since"] -= 120
    await sup.tend()
    await sup.tend()
    assert far["status"] == "unfinished" and close["status"] == "running" and close["granted"] == 1
    assert "came close" in "\n".join(Session.sessions["ops-a001"].sent)


async def test_the_desk_ends_an_assignment_and_derivation_from_its_parent(tmp_path, monkeypatch):
    from trajevo.production.assignments import decision_path, plan_next
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"max_revisions": 1})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    rejected(store, 1)
    await sup.tend()
    parent = store.assignments()["ops-a001"]["parent"]
    write_json(decision_path(store, "ops-a001"), {"reason": "the parent's world cannot hold this", "drop_parent": True})
    await sup.tend()
    item = store.assignments()["ops-a001"]
    assert item["status"] == "unfinished" and "ended by the desk" in item["note"] and parent in store.data["dropped_parents"]
    assert [planned["kind"] for planned in plan_next(store, cfg)] == ["build"]  # nothing else to derive from


async def test_a_session_with_nothing_handed_in_is_reminded_once(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE, assignments={"remind_minutes": 1})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    store.assignments()["ops-a001"]["started_at"] -= 120
    await sup.tend()
    await sup.tend()
    reminders = [m for m in Thread(store.root, "ops-a001").history() if m["kind"] == "reminder"]
    assert len(reminders) == 1 and "submit it now" in reminders[0]["body"]


async def test_a_live_session_hears_the_desk_while_it_works(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, ONE)
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    client = Session.sessions["ops-a001"]
    client.live, client.status = True, "running"
    runs.tell(store, "ops-a001", "Use refunds above 500 only.")
    await sup.tend()
    assert "refunds above 500" in client.sent[-1]  # delivered mid-turn, not when it goes idle



async def test_a_place_freed_goes_to_an_assignment_the_desk_answered_before_new_work(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 5}])
    store.set_load(cfg, producers=2)
    assert await sup.fill() == 2
    waiting = sup.assignments["ops-a001"]
    waiting.update(status="blocked", blocked_at=time.time())  # it asked the desk; its place went to other work
    assert await sup.fill() == 1  # nobody answered yet: the place is used
    Thread(store.root, "ops-a001").queue("user", "Go on with the second check.", 1)
    sup.assignments["ops-a003"]["status"] = "unfinished"  # a place frees up
    assert await sup.fill() == 0  # kept for the answered assignment, not handed to new work
    await sup.tend()
    assert sup.assignments["ops-a001"]["status"] == "running"


async def test_live_derive_session_reuses_same_env_and_stops_at_cap_or_high_context(tmp_path, monkeypatch):
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 6}],
                            assignments={"tasks_per_session": 2, "session_reuse_max_tokens": 100000})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    client = Session.sessions["ops-a001"]
    client.live = True
    client.alive = lambda: True
    # Seed's environment digest is shared by accepted task so handoff can derive on same env
    seed_key = next(iter(store.submissions()))
    seed_env = store.submission(seed_key)["environment"]
    k1 = accept(store, "ops", "first-derived", assignment="ops-a001", at=2)
    store.save_submission(k1, {**store.submission(k1), "environment": seed_env})
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "accepted"
    assert client.stopped == 0  # live session stayed alive and handed off
    assert "ops-a002" in store.assignments()
    follow = store.assignments()["ops-a002"]
    assert follow["kind"] == "derive" and follow["session_host"] == "ops-a001" and follow["status"] == "running"
    current = (store.assignment_dir("ops-a001") / ".trajevo/current.json").read_text(encoding="utf-8")
    assert '"ops-a002"' in current
    assert "follow-up derive assignment `ops-a002`" in client.sent[-1]

    # Second accepted task hits tasks_per_session=2 cap -> session stops cleanly
    k2 = accept(store, "ops", "second-derived", assignment="ops-a002", at=3)
    store.save_submission(k2, {**store.submission(k2), "environment": seed_env})
    await sup.tend()
    assert store.assignments()["ops-a002"]["status"] == "accepted"
    assert client.stopped == 1


async def test_live_derive_session_does_not_reuse_above_token_limit(tmp_path, monkeypatch):
    import json
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 6}],
                            assignments={"tasks_per_session": 3, "session_reuse_max_tokens": 50000})
    store.set_load(cfg, producers=1)
    await sup.fill()
    await sup.tend()
    client = Session.sessions["ops-a001"]
    client.live = True
    client.alive = lambda: True
    calls_log = store.layout.session_calls / "ops-a001-producer.jsonl"
    calls_log.parent.mkdir(parents=True, exist_ok=True)
    calls_log.write_text(json.dumps({
        "status": 200, "path": "v1/messages",
        "response": {"usage": {"input_tokens": 5000, "cache_read_input_tokens": 60000}},
    }) + "\n", encoding="utf-8")
    accept(store, "ops", "big-ctx-task", assignment="ops-a001", at=2)
    await sup.tend()
    assert store.assignments()["ops-a001"]["status"] == "accepted"
    assert "ops-a002" not in store.assignments() and client.stopped == 1
