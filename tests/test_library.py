"""The project's library: a run's references, worlds and accepted tasks kept for later runs; a
direction that starts from a world; seeds handed in again by adopt assignments, never counted."""
import json
import os
import time

import pytest

from conftest import config, run_at
from test_assignments import accept
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store
from trajevo.data.export import export_run
from trajevo.production import assignments as planner
from trajevo.production import references
from trajevo.production.directions import plan, validate
from trajevo.production.library import LIBRARY_FORMAT, Library
from trajevo.production.wiki import Wiki

DIRECTION = [{"id": "cards", "title": "Card servicing", "brief": "Card work", "count": 4, "parents": 1}]


def finished_run(tmp_path, name="first"):
    """A run that accepted a parent its build assignment made, with its references and analysis."""
    store = run_at(tmp_path, name=name, directions=DIRECTION)
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "o1.txt").write_text("An original task about replacing a lost card.", encoding="utf-8")
    references.declare(store, config(), texts, "the originals")
    (store.layout.references / "analysis.md").write_text("Customers call about cards; the agent verifies first.", encoding="utf-8")
    store.data["assignments"]["cards-a001"] = {"id": "cards-a001", "direction": "cards", "kind": "build", "parent": None,
                                               "status": "accepted", "created_at": 1}
    store.save()
    key = accept(store, "cards", "lost-card", assignment="cards-a001", at=1)
    write_json(store.layout.tasks / key / "solution.json", {"steps": [{"tool": "cards_freeze", "arguments": {}}]})
    (store.layout.evaluations / key).mkdir(parents=True)
    (store.layout.evaluations / key / "report.json").write_text("{}", encoding="utf-8")
    store.workspace("cards").mkdir(parents=True, exist_ok=True)
    (store.workspace("cards") / "summary.md").write_text("A bank's card desk; policies live in documents.", encoding="utf-8")
    return store, key


def test_a_run_adds_its_references_world_and_tasks_once(tmp_path):
    store, key = finished_run(tmp_path)
    library = Library(tmp_path)
    added = library.add(store.root)
    assert added["added"] == {"references": 1, "tasks": 1, "worlds": 1}
    assert library.add(store.root)["added"] == {}  # nothing twice
    ids = {item["id"] for item in library.listing()}
    sha = store.references()["sha256"][:16]
    assert ids == {f"references:{sha}", "world:first--cards", f"task:{key}"}
    task = library.item(f"task:{key}")
    assert task["made_by"] == "build" and task["depth"] == 0 and task["format"] == LIBRARY_FORMAT and task["environment"]
    assert (library.root / "environments" / task["environment"][:16] / "environment.json").is_file()
    shelf = library.path(f"references:{sha}")
    assert (shelf / "texts/o1.txt").is_file() and (shelf / "analyses/first.md").is_file()
    assert json.loads((shelf / "plans/first.json").read_text(encoding="utf-8"))["directions"][0]["accepted"] == 1
    assert (library.path("world:first--cards") / "summary.md").is_file()
    library.retire(f"task:{key}", "too easy")
    assert f"task:{key}" not in {item["id"] for item in library.listing()}
    assert library.note("world:first--cards", "good for card work")["note"] == "good for card work"


def test_a_direction_starts_from_a_library_world(tmp_path):
    store, _ = finished_run(tmp_path)
    Library(tmp_path).add(store.root)
    second = run_at(tmp_path, name="second", directions=DIRECTION)
    directions, notes = plan(second, {"target": 4, "directions": [{**DIRECTION[0], "world": "world:first--cards"}]})
    assert directions[0]["world"] == "world:first--cards" and "starts from" in notes[0]
    assert (second.workspace("cards") / "environment/environment.json").is_file()
    assert (second.workspace("cards") / "summary.md").is_file()
    second.data["assignments"]["cards-a001"] = {"id": "cards-a001", "direction": "cards", "kind": "build", "status": "running",
                                                "created_at": 1, "deadline": time.time() + 600}
    page = planner.render(second, config(), second.assignments()["cards-a001"], "trajevo")
    assert "world:first--cards" in page and "an earlier run (`first`)" in page
    with pytest.raises(ConfigError, match="no world:missing"):
        plan(second, {"directions": [{**DIRECTION[0], "world": "world:missing"}]})


def test_seeds_are_handed_in_again_and_are_not_counted(tmp_path):
    store, key = finished_run(tmp_path)
    Library(tmp_path).add(store.root)
    with pytest.raises(ConfigError, match="0 only when seeds"):
        validate([{**DIRECTION[0], "parents": 0}])
    second = run_at(tmp_path, name="second", directions=DIRECTION)
    plan(second, {"target": 4, "directions": [{**DIRECTION[0], "parents": 0, "seeds": [f"task:{key}"]}]})
    cfg = config()
    second.set_load(cfg, producers=3)
    (planned,) = planner.plan_next(second, cfg)  # nothing to derive from until the seed is in
    assert planned["kind"] == "adopt" and planned["seed"] == f"task:{key}" and planned["seed_task"] == "lost-card"
    second.data["assignments"][planned["id"]] = {**planned, "status": "running", "deadline": time.time() + 600}
    work = planner.prepare(second, planned)
    assert (work / "tasks/lost-card/instruction.md").is_file() and (work / "earlier/report.json").is_file()
    assert planner.environment_for(second, planned["id"], "cards", work / "tasks/lost-card") == work / "environment"
    assert (work / "environment/environment.json").is_file()
    page = planner.render(second, cfg, second.assignments()[planned["id"]], "trajevo")
    assert "hand in `lost-card` again" in page and "You work offline" in page
    assert planner.plan_next(second, cfg) == []  # the seed is taken
    second.data["assignments"][planned["id"]]["status"] = "accepted"
    seed = accept(second, "cards", "lost-card", assignment=planned["id"], at=5, seed=f"task:{key}")  # as hand_in marks it
    members = planner.pool(second)["cards"]
    assert planner.made(second, members) == []  # a parent, not a task of this run
    kinds = [(item["kind"], item.get("parent")) for item in planner.plan_next(second, cfg)]
    assert kinds == [("derive", seed)] * 3  # all four places still wanted, three free
    summary = export_run(second, cfg)
    assert summary["accepted_tasks"] == 0 and summary["filtered"] == {"seed from an earlier run": 1}


def test_a_seed_that_could_not_come_in_gives_way_to_a_build_and_is_tried_again_later(tmp_path):
    store, key = finished_run(tmp_path)
    Library(tmp_path).add(store.root)
    second = run_at(tmp_path, name="second", directions=DIRECTION)
    plan(second, {"target": 4, "directions": [{**DIRECTION[0], "parents": 0, "seeds": [f"task:{key}"]}]})
    cfg = config(budget={"unfinished_assignments": 1})
    (planned,) = planner.plan_next(second, cfg)
    second.data["assignments"][planned["id"]] = {**planned, "status": "unfinished", "ended_at": time.time() + 5}
    assert planner.paused(second, cfg, "cards") is None  # a seed says nothing about the direction
    (build,) = planner.plan_next(second, cfg)
    assert build["kind"] == "build"  # nothing to derive from: the direction makes its own parent
    second.data["assignments"][build["id"]] = {**build, "status": "running", "deadline": time.time() + 600}
    assert planner.plan_next(second, cfg) == []
    later = time.time() + 10  # the desk speaks after the seed's assignment ended
    (second.workspace("cards")).mkdir(parents=True, exist_ok=True)
    (second.workspace("cards") / "guidance.md").write_text("- try the seed again\n", encoding="utf-8")
    os.utime(second.workspace("cards") / "guidance.md", (later, later))
    assert [item["kind"] for item in planner.plan_next(second, cfg)] == ["adopt"]


def test_a_run_of_another_format_is_not_opened_and_an_item_of_another_format_is_not_used(tmp_path):
    store, key = finished_run(tmp_path, name="old")
    data = json.loads(store.path.read_text(encoding="utf-8"))
    store.path.write_text(json.dumps({**{k: v for k, v in data.items() if k != "format"}, "schema_version": 7}), encoding="utf-8")
    with pytest.raises(ConfigError, match="not a run of this TrajEvo"):
        Store(store.root)
    store.path.write_text(json.dumps(data), encoding="utf-8")
    library = Library(tmp_path)
    library.add(store.root)
    item = library.item(f"task:{key}")
    write_json(library.path(f"task:{key}") / "item.json", {**item, "format": LIBRARY_FORMAT + 1})
    second = run_at(tmp_path, name="second", directions=DIRECTION)
    with pytest.raises(ConfigError, match="library format"):
        plan(second, {"target": 4, "directions": [{**DIRECTION[0], "parents": 0, "seeds": [f"task:{key}"]}]})


def test_what_a_run_no_longer_in_the_project_recorded_stays_published(tmp_path):
    from trajevo.core.fsutil import remove_tree
    store, _ = finished_run(tmp_path, name="gone")
    wiki = Wiki(tmp_path, config())
    wiki.record("lesson", "verify-first", {"statement": "Verify the member before any card change."}, run="gone")
    remove_tree(store.root)
    assert "verify-first" in wiki.pack()
    run_at(tmp_path, name="waiting", references={"status": "pending"})
    wiki.record("lesson", "draft-only", {"statement": "Ask before closing a card."}, run="waiting")
    assert "draft-only" not in wiki.pack()  # a run still preparing publishes once its references are declared


def test_coverage_shows_the_tools_no_accepted_task_uses(tmp_path):
    store, key = finished_run(tmp_path)
    digest = store.submission(key)["environment"]
    write_json(store.layout.evaluations / f"environment-{digest[:16]}" / "tools.json",
               {"agent": [{"name": "cards_freeze"}, {"name": "cards_replace"}], "user": []})
    assert planner.coverage(store, "cards") == {"tools": 2, "used": {"cards_freeze": 1}, "unused": ["cards_replace"]}
    assert "none uses cards_replace" in planner.coverage_line(store, "cards")


def test_a_retired_or_incomplete_item_is_not_started_from_and_nothing_is_copied(tmp_path):
    store, key = finished_run(tmp_path)
    library = Library(tmp_path)
    library.add(store.root)
    second = run_at(tmp_path, name="second", directions=DIRECTION)
    other = {"id": "loans", "title": "Loans", "brief": "Loan work", "count": 2, "seeds": ["task:missing"]}
    with pytest.raises(ConfigError, match="no task:missing"):
        plan(second, {"target": 4, "directions": [{**DIRECTION[0], "world": "world:first--cards"}, other]})
    assert not (second.workspace("cards") / "environment").exists()  # checked before anything is copied
    environment = library.root / "environments" / library.item("world:first--cards")["environment"][:16]
    environment.rename(environment.with_name("moved"))
    with pytest.raises(ConfigError, match="missing from the library"):
        plan(second, {"target": 4, "directions": [{**DIRECTION[0], "world": "world:first--cards"}]})
    library.retire(f"task:{key}", "its checks are too loose")
    with pytest.raises(ConfigError, match="retired"):
        plan(second, {"target": 4, "directions": [{**DIRECTION[0], "parents": 0, "seeds": [f"task:{key}"]}]})


def test_material_a_harbor_task_builds_on_is_checked_against_the_originals(tmp_path):
    from trajevo.core.config import LeakageConfig
    from trajevo.evaluation.leakage import LeakageIndex, check_material
    original = "Replace the member's lost debit card, waive the fee for premier accounts and confirm the address " * 3
    index = LeakageIndex.build([("o1.txt", original)], 8)
    context = tmp_path / "base"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM trajevo-runtime:24.04\nCOPY notes.txt /data/\n", encoding="utf-8")
    (context / "notes.txt").write_text("Branch opening hours and the product list.", encoding="utf-8")
    assert check_material(context, "base", index, LeakageConfig()) == []
    (context / "notes.txt").write_text("Example task: " + original, encoding="utf-8")
    assert check_material(context, "base", index, LeakageConfig())
