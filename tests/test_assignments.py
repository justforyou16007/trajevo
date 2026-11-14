"""Assignments: one build assignment per direction until it has its parents, derive assignments
from accepted tasks, parents spread over families, and when a direction pauses."""
import os
import time

import pytest

from conftest import config, run_at
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.production import assignments as planner
from trajevo.production import ledger

TWO = [{"id": "a", "title": "A", "brief": "Work on a", "count": 3}, {"id": "b", "title": "B", "brief": "Work on b", "count": 2}]


def accept(store, direction, task, assignment=None, at=1.0, track="harness", instruction=None, seed=None, uncounted=None):
    """An accepted task as `trajevo submit` leaves it: frozen, its environment kept, in the ledger."""
    key = f"{direction}-{task}-{int(at * 1000):016x}"
    frozen = store.layout.tasks / key
    frozen.mkdir(parents=True)
    (frozen / "instruction.md").write_text(instruction or f"Do the {task} work for {direction}.", encoding="utf-8")
    write_json(frozen / "task.json", {"mode": "tool_calling"})
    digest = f"{abs(hash(key)):064d}"[:64]
    (store.layout.environments / digest[:16] / "servers").mkdir(parents=True, exist_ok=True)
    write_json(store.layout.environments / digest[:16] / "environment.json", {"servers": []})
    store.save_submission(key, {"key": key, "direction": direction, "task": task, "track": track, "environment": digest,
                                "status": "accepted", "submitted_at": at, "assignment": assignment, **({"seed": seed} if seed else {}),
                                **({"uncounted": uncounted} if uncounted else {}),
                                "attempts": [{"graded": True, "passed": True, "agent_tool_calls": 7}]})
    ledger.record(store, key, "submission", store.layout.submissions / f"{key}.json")
    return key


def adopt(store, planned, status="running"):
    for item in planned:
        store.data["assignments"][item["id"]] = {**item, "status": status, "deadline": time.time() + 600}
    store.save()


def test_each_direction_starts_with_one_build_assignment(tmp_path):
    store = run_at(tmp_path, directions=TWO)
    cfg = config()
    store.set_load(cfg, producers=8)
    planned = planner.plan_next(store, cfg)
    assert [(item["direction"], item["kind"]) for item in planned] == [("a", "build"), ("b", "build")]
    assert all(item["minutes"] == 180 for item in planned)  # only a backstop: revisions end an assignment
    adopt(store, planned)
    assert planner.plan_next(store, cfg) == []  # nothing to derive from yet, and one builder each


def test_derivation_starts_with_the_first_parent_beside_the_next_build(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10, "parents": 2}])
    cfg = config()
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "build", "parent": None,
                                           "status": "accepted", "created_at": 1}
    first = accept(store, "a", "t1", assignment="a-a001", at=1)
    store.set_load(cfg, producers=4)
    planned = planner.plan_next(store, cfg)
    assert [item["kind"] for item in planned] == ["derive", "build", "derive", "derive"]  # derivation never waits
    assert all(item["parent"] == first for item in planned if item["kind"] == "derive")
    adopt(store, planned)
    build = next(item["id"] for item in planned if item["kind"] == "build")
    store.data["assignments"][build]["status"] = "accepted"
    accept(store, "a", "t2", assignment=build, at=2)  # the second parent: no more builds
    store.set_load(cfg, producers=6)
    assert [item["kind"] for item in planner.plan_next(store, cfg)] == ["derive", "derive", "derive"]


def test_derivations_spread_over_families_and_stop_at_the_depth_limit(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 20, "parents": 2}])
    cfg = config(assignments={"max_depth": 1})
    root_one = accept(store, "a", "one", at=1)
    root_two = accept(store, "a", "two", at=2)
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "derive", "parent": root_one,
                                           "parent_task": "one", "track": "harness", "status": "accepted", "created_at": 3}
    child = accept(store, "a", "one-a001", assignment="a-a001", at=3)
    assert planner.lineage(store, child, store.assignments()) == (root_one, 1)
    store.set_load(cfg, producers=3)
    planned = planner.plan_next(store, cfg)
    assert [item["parent"] for item in planned] == [root_two, root_one, root_two]  # the child is at the depth limit


def test_least_served_directions_get_the_free_places(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10},
                                         {"id": "b", "title": "B", "brief": "b", "count": 10}])
    cfg = config()
    store.set_load(cfg, producers=1)
    adopt(store, planner.plan_next(store, cfg))
    store.data["assignments"]["a-a001"]["status"] = "unfinished"
    assert [item["direction"] for item in planner.plan_next(store, cfg)] == ["b"]  # a was served, b not yet


def test_the_pause_counts_outcomes_in_the_order_they_ended(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 9}])
    cfg = config(budget={"unfinished_assignments": 2})
    os.utime(store.layout.directions, (1, 1))
    now = time.time()
    for number, (name, status, ended) in enumerate([("a-a001", "unfinished", now - 30), ("a-a002", "unfinished", now - 20),
                                                    ("a-a003", "accepted", now - 10)]):
        store.data["assignments"][name] = {"id": name, "direction": "a", "kind": "build", "status": status,
                                           "created_at": 10 - number, "ended_at": ended}
    assert planner.paused(store, cfg, "a") is None
    store.data["assignments"]["a-a003"]["ended_at"] = now - 40
    assert planner.paused(store, cfg, "a") and planner.plan_next(store, cfg) == []
    (store.workspace("a")).mkdir(parents=True)
    (store.workspace("a") / "guidance.md").write_text("- try smaller tasks\n", encoding="utf-8")
    assert planner.paused(store, cfg, "a") is None


def test_a_derive_assignment_starts_from_its_parent_and_works_offline(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "Ledger work", "count": 3}])
    cfg = config()
    key = accept(store, "a", "clear-dupes-a002", at=1)
    (store.layout.evaluations / key).mkdir(parents=True)
    (store.layout.evaluations / key / "solver-001.md").write_text("the solver cleared EX-7", encoding="utf-8")
    store.set_load(cfg, producers=1)
    store.data["assignments"]["a-a009"] = {"id": "a-a009", "direction": "a", "kind": "build", "status": "unfinished", "created_at": 0}
    (planned,) = planner.plan_next(store, cfg)
    assert planned["kind"] == "derive" and planner.copy_name(planned) == "clear-dupes-a010"
    store.data["assignments"][planned["id"]] = {**planned, "deadline": time.time() + 2700}
    work = planner.prepare(store, planned)
    assert (work / "tasks/clear-dupes-a010/instruction.md").is_file() and (work / "environment/environment.json").is_file()
    assert (work / "parent/solver-001.md").read_text(encoding="utf-8") == "the solver cleared EX-7"
    frozen = planner.environment_for(store, planned["id"], "a", work / "tasks/clear-dupes-a010")
    assert frozen == store.layout.environments / store.submission(key)["environment"][:16]  # its world, not the copy
    page = planner.render(store, cfg, store.assignments()[planned["id"]], "trajevo")
    assert "You work offline" in page and "Ledger work" in page and "Inputs it names" not in page
    assert store.data["prompt"] not in page  # the request names the reference; a deriver does not need it
    assert "### `instruction.md`" in page and "Do the clear-dupes-a002 work" in page  # the parent's files, on the page
    write_json(store.layout.evaluations / f"environment-{store.submission(key)['environment'][:16]}" / "tools.json",
               {"agent": [{"name": "ledger_clear", "description": "Clear an entry.",
                           "inputSchema": {"properties": {"entry_id": {"type": "string"}, "note": {"type": "string"}},
                                           "required": ["entry_id"]}}], "user": []})
    page = planner.render(store, cfg, store.assignments()[planned["id"]], "trajevo")
    assert "`ledger_clear(entry_id: string, note?: string)`: Clear an entry." in page


def test_the_summary_reaches_derivers_unless_it_repeats_an_original(tmp_path):
    original = "Refund the duplicate card charge after verifying the member with two factors and log the dispute " * 3
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3}])
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "t1.txt").write_text(original, encoding="utf-8")
    from trajevo.production import references
    references.declare(store, config(), texts, "the originals")
    shared = store.workspace("a")
    shared.mkdir(parents=True)
    (shared / "summary.md").write_text("Customers call a bank; the agent checks identity first and follows policy documents.",
                                       encoding="utf-8")
    text, problem = planner.shared_summary(store, config(), "a")
    assert text and problem is None
    (shared / "summary.md").write_text("Example: " + original, encoding="utf-8")
    text, problem = planner.shared_summary(store, config(), "a")
    assert text is None and "repeats the original task" in problem


def test_trouble_summarises_why_a_task_was_refused():
    item = {"status": "rejected", "review": {"failed": [{"criterion": "behavior_in_tests", "explanation": "checks the wording"}]},
            "attempts": [{"graded": True, "passed": False, "problem": "wrong total"}]}
    assert planner.trouble(item) == "behavior_in_tests: checks the wording; the solver failed: wrong total"


def test_on_one_place_a_direction_alternates_derives_with_the_builds_it_wants(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10, "parents": 3}])
    cfg = config()
    store.set_load(cfg, producers=1)
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "build", "parent": None,
                                           "status": "accepted", "created_at": 1}
    accept(store, "a", "t1", assignment="a-a001", at=1)
    kinds = []
    for round_ in range(4):  # each assignment ends (unfinished, so nothing new to count) before the next place
        (item,) = planner.plan_next(store, cfg, now=10 + round_)
        kinds.append(item["kind"])
        store.data["assignments"][item["id"]] = {**item, "status": "cancelled", "ended_at": 10 + round_}
    assert kinds == ["derive", "build", "derive", "build"]


def test_the_first_plan_fixes_the_target_and_later_shares_do_not_move_it(tmp_path):
    from trajevo.production.directions import plan
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 20},
                                         {"id": "b", "title": "B", "brief": "b", "count": 20}])
    plan(store, {"directions": [{"id": "a", "brief": "b", "count": 30}, {"id": "b", "brief": "b", "count": 0}]})
    assert store.target() == 40  # b dropped: a takes its places, the run still wants 40
    first = run_at(tmp_path, name="first")
    first.layout.target.unlink()
    with pytest.raises(ConfigError, match="first plan names the run's target"):
        plan(first, {"directions": [{"id": "a", "brief": "b", "count": 3}]})
    with pytest.raises(ConfigError, match="a plan is"):
        plan(first, [{"id": "a", "brief": "b", "count": 3}])
    plan(store, {"target": 50, "directions": [{"id": "a", "brief": "b", "count": 30}]})
    assert store.target() == 50


def test_nothing_is_handed_out_beyond_the_run_target(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3, "parents": 3}])
    cfg = config()
    accept(store, "a", "one", at=1)
    store.set_load(cfg, producers=4)
    assert [item["kind"] for item in planner.plan_next(store, cfg)] == ["derive", "build"]  # two tasks are left


def test_a_saturated_direction_waits_for_a_new_parent_and_others_take_its_places(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 4, "parents": 1},
                                         {"id": "b", "title": "B", "brief": "b", "count": 4, "parents": 1}])
    cfg = config(assignments={"saturation": 2})
    os.utime(store.layout.directions, (1, 1))
    for direction in ("a", "b"):
        store.data["assignments"][f"{direction}-a001"] = {"id": f"{direction}-a001", "direction": direction, "kind": "build",
                                                          "status": "accepted", "created_at": 1, "ended_at": 2}
        accept(store, direction, f"{direction}-root", assignment=f"{direction}-a001", at=1)
    now = time.time()
    for number in (2, 3):
        store.data["assignments"][f"a-a00{number}"] = {"id": f"a-a00{number}", "direction": "a", "kind": "derive",
                                                       "parent": None, "status": "unfinished", "created_at": number,
                                                       "ended_at": now + number, "note": "its 3 revisions were not accepted"}
    assert "2 derive assignments in a row" in planner.saturated(store, cfg, "a")
    store.set_load(cfg, producers=8)
    kinds = [(item["direction"], item["kind"]) for item in planner.plan_next(store, cfg)]
    assert ("a", "build") in kinds and ("a", "derive") not in kinds  # a new parent, no more derivation for now
    assert kinds.count(("b", "derive")) == 5  # b takes what a leaves, past its share: 8 wanted, 1 in a, 1 accepted in b
    assert planner.cap({"count": 4}, cfg) == 8


def test_the_run_completes_on_its_target_not_on_every_share(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 1},
                                         {"id": "b", "title": "B", "brief": "b", "count": 1}])
    write_json(store.layout.target, {"target": 2})
    accept(store, "a", "one", at=1)
    accept(store, "a", "two", at=2)
    assert planner.plan_next(store, config()) == []  # a took b's share: the run has its two


def test_notes_reach_derivers_only_when_they_do_not_repeat_an_original(tmp_path):
    original = "Refund the duplicate card charge after verifying the member with two factors and log the dispute " * 3
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3}])
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "t1.txt").write_text(original, encoding="utf-8")
    from trajevo.production import references
    references.declare(store, config(), texts, "the originals")
    key = accept(store, "a", "one", at=1)
    store.data["assignments"]["a-a002"] = {"id": "a-a002", "direction": "a", "kind": "derive", "parent": key, "parent_task": "one",
                                           "track": "harness", "status": "running", "minutes": 45, "deadline": time.time() + 99}
    (store.workspace("a")).mkdir(parents=True, exist_ok=True)
    (store.workspace("a") / "notes.md").write_text("- [a-a001] seed amounts in cents\n", encoding="utf-8")
    page = planner.render(store, config(), store.assignments()["a-a002"], "trajevo")
    assert "seed amounts in cents" in page and "notes.md" not in page
    (store.workspace("a") / "notes.md").write_text("- [a-a001] the original said: " + original, encoding="utf-8")
    assert "the original said" not in planner.render(store, config(), store.assignments()["a-a002"], "trajevo")



def test_a_build_that_made_a_parent_the_student_found_easy_does_not_pause_its_direction(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 9}])
    cfg = config(budget={"unfinished_assignments": 2})
    os.utime(store.layout.directions, (1, 1))
    now = time.time()
    for number, name in enumerate(("a-a001", "a-a002")):
        store.data["assignments"][name] = {"id": name, "direction": "a", "kind": "build", "status": "unfinished",
                                           "created_at": 10 + number, "ended_at": now - 30 + number}
    accept(store, "a", "first", assignment="a-a001", at=1, uncounted="the student passed 4 of 4 tries")
    assert planner.paused(store, cfg, "a") is None  # a-a001 made a parent; one failing build is no streak of two
    store.data["assignments"]["a-a003"] = {"id": "a-a003", "direction": "a", "kind": "build", "status": "unfinished",
                                           "created_at": 13, "ended_at": now - 10}
    assert planner.paused(store, cfg, "a")


def test_one_more_revision_for_an_uncounted_task_asks_for_the_right_change(tmp_path):
    store = run_at(tmp_path)
    for verdict, word in (("too_easy", "harder"), ("too_hard", "easier")):
        name = f"ops-{verdict}"
        store.save_submission(f"{name}-1", {"direction": "ops", "task": verdict, "status": "accepted", "assignment": name,
                                            "submitted_at": 1, "uncounted": "the student passed ...",
                                            "attempts": [{"graded": True, "passed": True, "rewards": {"partial_credit": 0.9}}],
                                            "student": {"verdict": verdict}})
        assert "does not count" in planner.near_miss(store, name)
        assert word in planner.retry_advice(store, name) and "shorter" not in planner.retry_advice(store, name)
