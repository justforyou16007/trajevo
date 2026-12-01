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
    # The page names the tools; their arguments are in parent/tools.md, read once.
    assert "**agent tools**: `ledger_clear`" in page and "entry_id" not in page
    assert "`ledger_clear(entry_id: string, note?: string)`: Clear an entry." in (work / "parent/tools.md").read_text(encoding="utf-8")


def test_a_derive_page_shows_what_makes_the_parent_and_points_to_its_data(tmp_path):
    from trajevo.production.parent import parent_files
    task = tmp_path / "t"
    (task / "seed").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "instruction.md").write_text("Clear the duplicate entries.", encoding="utf-8")
    (task / "tests/verify.py").write_text("print('ok')", encoding="utf-8")
    (task / "seed/ledger.json").write_text('{"entries": [{"id": "E1"}, {"id": "E2"}]}', encoding="utf-8")
    shown = parent_files(task)
    assert "### `instruction.md`" in shown and "### `tests/verify.py`" in shown
    assert "### `seed/ledger.json`" not in shown and "- `seed/ledger.json`:" in shown and "entries (2 items)" in shown


def test_a_deriver_reads_the_reference_summary_in_its_workspace(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 3}])
    from trajevo.production import references
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "t1.txt").write_text("Refund the duplicate card charge after checking the member. " * 3, encoding="utf-8")
    references.declare(store, config(), texts, "the originals")
    (store.workspace("a")).mkdir(parents=True, exist_ok=True)
    (store.workspace("a") / "summary.md").write_text("Customers write to a ledger desk; replies are short.", encoding="utf-8")
    item = {"id": "a-a002", "direction": "a", "kind": "derive", "track": "harness", "parent": "missing", "parent_task": "p"}
    page = planner.render(store, config(), item, "trajevo")
    assert "`reference.md`" in page and "replies are short" not in page
    assert "replies are short" in (store.workspace("a") / "a-a002/reference.md").read_text(encoding="utf-8")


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



def test_a_build_that_made_a_parent_the_model_found_easy_does_not_pause_its_direction(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 9}])
    cfg = config(budget={"unfinished_assignments": 2})
    os.utime(store.layout.directions, (1, 1))
    now = time.time()
    for number, name in enumerate(("a-a001", "a-a002")):
        store.data["assignments"][name] = {"id": name, "direction": "a", "kind": "build", "status": "unfinished",
                                           "created_at": 10 + number, "ended_at": now - 30 + number}
    accept(store, "a", "first", assignment="a-a001", at=1, uncounted="the model passed 4 of 4 tries")
    assert planner.paused(store, cfg, "a") is None  # a-a001 made a parent; one failing build is no streak of two
    store.data["assignments"]["a-a003"] = {"id": "a-a003", "direction": "a", "kind": "build", "status": "unfinished",
                                           "created_at": 13, "ended_at": now - 10}
    assert planner.paused(store, cfg, "a")


def test_one_more_revision_for_an_uncounted_task_asks_for_the_right_change(tmp_path):
    store = run_at(tmp_path)
    for verdict, word in (("too_easy", "harder"), ("too_hard", "easier")):
        name = f"ops-{verdict}"
        store.save_submission(f"{name}-1", {"direction": "ops", "task": verdict, "status": "accepted", "assignment": name,
                                            "submitted_at": 1, "uncounted": "the model passed ...",
                                            "attempts": [{"graded": True, "passed": True, "rewards": {"partial_credit": 0.9}}],
                                            "difficulty": {"verdict": verdict}})
        assert "does not count" in planner.near_miss(store, name)
        assert word in planner.retry_advice(store, name) and "shorter" not in planner.retry_advice(store, name)


def test_parent_selection_penalizes_unfinished_derivations_and_bloated_verifiers(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10}])
    healthy = accept(store, "a", "healthy", at=2)
    bloated = accept(store, "a", "bloated", at=1)
    # Give bloated an oversized verify.py (> 35 KB) even though it is older
    (store.layout.tasks / bloated / "tests").mkdir(parents=True, exist_ok=True)
    (store.layout.tasks / bloated / "tests/verify.py").write_text("#" * 40000, encoding="utf-8")
    members = [(bloated, store.submission(bloated)), (healthy, store.submission(healthy))]
    chosen_key, _ = planner.choose_parent(store, members, [])
    assert chosen_key == healthy

    # Now make healthy equal in size, give bloated an unfinished derivation
    (store.layout.tasks / bloated / "tests/verify.py").write_text("ok", encoding="utf-8")
    everything = [{"id": "a-a001", "direction": "a", "kind": "derive", "parent": bloated, "status": "unfinished"}]
    chosen_key, _ = planner.choose_parent(store, members, everything)
    assert chosen_key == healthy


def test_derive_prepare_creates_solver_summary_and_world_index(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 5}])
    key = accept(store, "a", "parent-one", at=1)
    digest = store.submission(key)["environment"][:16]
    base_dir = store.layout.environments / digest / "base"
    base_dir.mkdir(parents=True, exist_ok=True)
    write_json(base_dir / "accounts.json", {"accounts": {"A-1": {"name": "Alice"}, "A-2": {"name": "Bob"}}})
    ev_dir = store.layout.evaluations / key / "solver-001" / "out"
    ev_dir.mkdir(parents=True, exist_ok=True)
    write_json(ev_dir / "result.json", {"actions": [{"side": "agent", "tool": "get_account", "arguments": {"id": "A-1"}, "error": False}]})
    item = {"id": "a-a002", "direction": "a", "kind": "derive", "parent": key, "parent_task": "parent-one", "track": "harness"}
    work = planner.prepare(store, item)
    summary_md = (work / "parent/solver-summary.md").read_text(encoding="utf-8")
    world_md = (work / "parent/world-index.md").read_text(encoding="utf-8")
    assert "get_account" in summary_md and "A-1" in summary_md
    assert "base/accounts.json" in world_md and "A-1=Alice" in world_md


def test_parent_files_handles_large_files_and_oserror_cleanly(tmp_path, monkeypatch):
    from trajevo.production import parent
    task = tmp_path / "t"
    task.mkdir()
    (task / "instruction.md").write_text("hi", encoding="utf-8")
    (task / "big.json").write_text("{" + " " * 200 + "}", encoding="utf-8")
    (task / "bin.dat").write_bytes(b"\xff\xfe\x00\x01")
    monkeypatch.setattr(parent, "MAX_DESCRIBE_BYTES", 50)
    shown = parent.parent_files(task)
    assert "large file" in shown and "binary, 4 bytes" in shown


def test_balanced_parent_selection_fans_out_root_before_linear_chain(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 20, "parents": 1}])
    root = accept(store, "a", "root", at=1)
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "derive", "parent": root,
                                           "parent_task": "root", "track": "harness", "status": "accepted", "created_at": 2}
    child = accept(store, "a", "root-a001", assignment="a-a001", at=2)
    members = [(root, store.submission(root)), (child, store.submission(child))]
    # root has depth=0, uses=1 -> score 1 (depth 0); child has depth=1, uses=0 -> score 1 (depth 1): root wins tie
    first_key, _ = planner.choose_parent(store, members, list(store.assignments().values()))
    assert first_key == root
    # After root has 2 children (score 2), child (depth=1, uses=0 -> score 1) is chosen next
    everything = [*store.assignments().values(),
                  {"id": "a-a002", "direction": "a", "kind": "derive", "parent": root, "status": "running"}]
    second_key, _ = planner.choose_parent(store, members, everything)
    assert second_key == child


def test_final_five_percent_tail_suppresses_nominal_builds_but_allows_saturated_build(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 100, "parents": 20}])
    cfg = config()
    # 95 accepted tasks -> left=5, tail_window=round(100*0.05)=5 -> left <= tail_window -> no nominal build
    for i in range(95):
        accept(store, "a", f"t{i}", at=1 + i)
    store.set_load(cfg, producers=4)
    planned = planner.plan_next(store, cfg)
    assert len(planned) == 4 and all(item["kind"] == "derive" for item in planned)

    # If the direction becomes saturated even in the tail, a build is still allowed
    now = time.time()
    os.utime(store.layout.directions, (1, 1))
    for i in range(3):
        store.data["assignments"][f"a-a{900 + i}"] = {"id": f"a-a{900 + i}", "direction": "a", "kind": "derive",
                                                      "status": "unfinished", "created_at": 1000 + i, "ended_at": now + i}
    planned_sat = planner.plan_next(store, cfg)
    assert [item["kind"] for item in planned_sat] == ["build"]


def test_salvage_picks_oracle_passing_unfinished_task_and_prepares_workspace(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 10, "parents": 1}])
    cfg = config()
    parent_key = accept(store, "a", "root", at=1)
    env_digest = store.submission(parent_key)["environment"]
    # Add a solution.json to root so tool-examples.md gets populated too
    write_json(store.layout.tasks / parent_key / "solution.json", {
        "steps": [{"tool": "ops_lookup", "arguments": {"id": "A-1", "verbose": True}}]
    })
    # Unfinished derive assignment whose last rejected revision passed oracle & failed nop
    bad_key = "a-almost-0001"
    frozen = store.layout.tasks / bad_key
    frozen.mkdir(parents=True)
    (frozen / "instruction.md").write_text("Almost working task.", encoding="utf-8")
    write_json(frozen / "task.json", {"mode": "tool_calling"})
    ev_dir = store.layout.evaluations / bad_key
    ev_dir.mkdir(parents=True)
    (ev_dir / "report.json").write_text('{"status": "rejected"}', encoding="utf-8")
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "derive", "parent": parent_key,
                                           "parent_task": "root", "status": "unfinished", "created_at": 2, "ended_at": 10}
    store.save_submission(bad_key, {
        "key": bad_key, "direction": "a", "task": "almost", "track": "harness", "environment": env_digest,
        "assignment": "a-a001", "status": "rejected", "submitted_at": 9,
        "check": {"passed": True}, "siblings": {"passed": True},
        "oracle": {"graded": True, "passed": True}, "nop": {"graded": True, "passed": False},
        "attempts": [{"graded": True, "passed": False, "problem": "off by one"}],
    })
    store.set_load(cfg, producers=1)
    (planned,) = planner.plan_next(store, cfg)
    assert planned["kind"] == "salvage" and planned["salvage_from"] == "a-a001" and planned["salvage_task"] == "almost"
    assert planned["minutes"] == cfg.assignments.salvage_backstop_minutes
    assert planner.revision_limit(planned, cfg) == cfg.assignments.salvage_max_revisions
    store.data["assignments"][planned["id"]] = {**planned, "deadline": time.time() + 1800}
    work = planner.prepare(store, planned)
    assert (work / "tasks/almost/instruction.md").is_file()
    assert (work / "earlier/report.json").is_file()
    examples_md = (work / "earlier/tool-examples.md").read_text(encoding="utf-8")
    assert "ops_lookup" in examples_md and "A-1" in examples_md
    page = planner.render(store, cfg, store.assignments()[planned["id"]], "trajevo")
    assert "Your job: rescue `almost`" in page and "earlier/tool-examples.md" in page


def test_family_descendants_cap_stops_deriving_and_triggers_new_parent_build(tmp_path):
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 20, "parents": 1}])
    cfg = config(assignments={"max_family_descendants": 2, "max_depth": 3})
    root = accept(store, "a", "root", at=1)
    # Depth-1 child and depth-2 grandchild both belong to `root`'s family -> total 2 descendants (at cap)
    store.data["assignments"]["a-a001"] = {"id": "a-a001", "direction": "a", "kind": "derive", "parent": root,
                                           "parent_task": "root", "track": "harness", "status": "accepted", "created_at": 2}
    child = accept(store, "a", "root-a001", assignment="a-a001", at=2)
    store.data["assignments"]["a-a002"] = {"id": "a-a002", "direction": "a", "kind": "derive", "parent": child,
                                           "parent_task": "root-a001", "track": "harness", "status": "accepted", "created_at": 3}
    accept(store, "a", "root-a002", assignment="a-a002", at=3)
    store.set_load(cfg, producers=4)
    planned = planner.plan_next(store, cfg)
    # Family reached max_family_descendants=2 across all depths -> no more derives from it, triggers a new build
    assert [item["kind"] for item in planned] == ["build"]

    # Also verify cap enforcement within a single planning batch (live + planned count toward cap)
    store2 = run_at(tmp_path / "b", directions=[{"id": "a", "title": "A", "brief": "b", "count": 20, "parents": 1}])
    accept(store2, "a", "root", at=1)
    store2.set_load(cfg, producers=5)
    planned2 = planner.plan_next(store2, cfg)
    assert [item["kind"] for item in planned2] == ["derive", "derive", "build"]
