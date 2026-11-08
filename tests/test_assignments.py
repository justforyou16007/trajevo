"""Assignments: one build assignment per direction until it has its parents, derive assignments
from accepted tasks, parents spread over families, and when a direction pauses."""
import os
import time

from conftest import config, run_at
from trajevo.core.fsutil import write_json
from trajevo.production import assignments as planner
from trajevo.production import ledger

TWO = [{"id": "a", "title": "A", "brief": "Work on a", "count": 3}, {"id": "b", "title": "B", "brief": "Work on b", "count": 2}]


def accept(store, direction, task, assignment=None, at=1.0, track="harness", instruction=None):
    """An accepted task as `trajevo submit` leaves it: frozen, its environment kept, in the ledger."""
    key = f"{direction}-{task}-{int(at * 1000):016x}"
    frozen = store.root / "tasks" / key
    frozen.mkdir(parents=True)
    (frozen / "instruction.md").write_text(instruction or f"Do the {task} work for {direction}.", encoding="utf-8")
    write_json(frozen / "task.json", {"mode": "tool_calling"})
    digest = f"{abs(hash(key)):064d}"[:64]
    (store.root / "environments" / digest[:16] / "servers").mkdir(parents=True, exist_ok=True)
    write_json(store.root / "environments" / digest[:16] / "environment.json", {"servers": []})
    store.save_submission(key, {"key": key, "direction": direction, "task": task, "track": track, "environment": digest,
                                "status": "accepted", "submitted_at": at, "assignment": assignment,
                                "attempts": [{"graded": True, "passed": True, "agent_tool_calls": 7}]})
    ledger.record(store, key, "submission", store.root / "submissions" / f"{key}.json")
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


def test_an_accepted_parent_starts_derivation_and_builds_go_on_until_the_parents(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10, "parents": 2}])
    cfg = config()
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "build", "parent": None,
                                           "status": "accepted", "created_at": 1}
    first = accept(store, "a", "t1", assignment="a-a001", at=1)
    store.set_load(cfg, producers=4)
    planned = planner.plan_next(store, cfg)
    assert [item["kind"] for item in planned] == ["build", "derive", "derive", "derive"]
    assert all(item["parent"] == first for item in planned[1:])
    adopt(store, planned)
    store.data["assignments"]["a-a002"]["status"] = "accepted"
    accept(store, "a", "t2", assignment="a-a002", at=2)  # the second parent: no more builds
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
    os.utime(store.root / "directions.json", (1, 1))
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
    (store.root / "evaluations" / key).mkdir(parents=True)
    (store.root / "evaluations" / key / "solver-001.md").write_text("the solver cleared EX-7", encoding="utf-8")
    store.set_load(cfg, producers=1)
    store.data["assignments"]["a-a009"] = {"id": "a-a009", "direction": "a", "kind": "build", "status": "unfinished", "created_at": 0}
    (planned,) = planner.plan_next(store, cfg)
    assert planned["kind"] == "derive" and planner.copy_name(planned) == "clear-dupes-a010"
    store.data["assignments"][planned["id"]] = {**planned, "deadline": time.time() + 2700}
    work = planner.prepare(store, planned)
    assert (work / "tasks/clear-dupes-a010/instruction.md").is_file() and (work / "environment/environment.json").is_file()
    assert (work / "parent/solver-001.md").read_text(encoding="utf-8") == "the solver cleared EX-7"
    frozen = planner.environment_for(store, planned["id"], "a", work / "tasks/clear-dupes-a010")
    assert frozen == store.root / "environments" / store.submission(key)["environment"][:16]  # its world, not the copy
    page = planner.render(store, cfg, store.assignments()[planned["id"]], "trajevo")
    assert "You work offline" in page and "Ledger work" in page and "Inputs it names" not in page
    assert store.data["prompt"] not in page  # the request names the reference; a deriver does not need it


def test_the_summary_reaches_derivers_unless_it_repeats_an_original(tmp_path):
    original = "Refund the duplicate card charge after verifying the member with two factors and log the dispute " * 3
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3}])
    texts = store.root / "references/texts"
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


def test_places_for_the_parents_still_wanted_are_kept_from_derivations(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3, "parents": 3}])
    cfg = config()
    accept(store, "a", "one", at=1)
    store.set_load(cfg, producers=4)
    assert [item["kind"] for item in planner.plan_next(store, cfg)] == ["build"]  # the other place waits for a parent


def test_notes_reach_derivers_only_when_they_do_not_repeat_an_original(tmp_path):
    original = "Refund the duplicate card charge after verifying the member with two factors and log the dispute " * 3
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3}])
    texts = store.root / "references/texts"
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

