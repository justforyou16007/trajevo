"""The run on disk: manifest, directions, references, load, snapshots, submissions and the ledger."""
import asyncio
import json

import pytest

from conftest import config, run_at
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.slots import busy, slot
from trajevo.core.state import Store
from trajevo.production import ledger
from trajevo.production.directions import plan, validate


def test_directions_and_references_live_in_their_own_files(tmp_path):
    store = run_at(tmp_path)
    assert store.direction("ops")["count"] == 2 and store.references()["status"] == "not_applicable"
    with pytest.raises(ConfigError, match="no direction"):
        store.direction("missing")
    # The supervisor's manifest never overwrites what the desk planned meanwhile.
    plan(store, [{"id": "ops", "brief": "More ledger work", "count": 5}])
    store.data["status"] = "producing"
    store.save()
    assert Store(store.root).direction("ops")["count"] == 5


def test_directions_are_guidance_checked_for_shape_only():
    assert validate({"directions": [{"id": "ops", "brief": "Ledger work", "count": 0}]})[0]["title"] == "ops"
    for wrong, message in (([], "non-empty"), ([{"id": "Ops", "brief": "b", "count": 1}], "lowercase"),
                           ([{"id": "a", "brief": "", "count": 1}], "brief"), ([{"id": "a", "brief": "b", "count": -1}], "count"),
                           ([{"id": "a", "brief": "b", "count": 1, "track": "harbor"}], "unknown direction fields"),
                           ([{"id": "a", "brief": "b", "count": 1}, {"id": "a", "brief": "c", "count": 1}], "distinct")):
        with pytest.raises(ConfigError, match=message):
            validate(wrong)


def test_the_desk_sets_the_load_and_limits_may_change_when_continuing(tmp_path):
    cfg = config(sessions={"max_running": 3})
    store = run_at(tmp_path, cfg)
    assert store.load(cfg) == {"producers": 3, "trials": 8, "harbor": 2}
    assert store.set_load(cfg, trials=12)["trials"] == 12 and store.load(cfg)["producers"] == 3
    with pytest.raises(ConfigError, match="at least 1"):
        store.set_load(cfg, trials=0)
    store.check_config(config(sessions={"max_running": 9}, harness={"concurrency": 2}))  # adjustable
    with pytest.raises(ConfigError, match="fork the run"):
        store.check_config(config(harness={"protocol": "anthropic"}))


def test_a_snapshot_is_content_addressed_and_never_silently_replaced(tmp_path):
    store = run_at(tmp_path)
    task = tmp_path / "work/t"
    write_json(task / "task.json", {"mode": "tool_calling"})
    key, frozen = store.snapshot(task, "ops", "t")
    assert key == store.snapshot(task, "ops", "t")[0] and key != store.snapshot(task, "ops", "t", "env-b")[0]
    write_json(frozen / "task.json", {"mode": "conversation"})
    with pytest.raises(ConfigError, match="changed"):
        store.snapshot(task, "ops", "t")


def test_an_edited_verdict_is_noticed(tmp_path):
    store = run_at(tmp_path)
    for name in ("a", "b"):
        path = store.root / "submissions" / f"{name}.json"
        write_json(path, {"status": "accepted"})
        ledger.record(store, name, "submission", path)
    good, problems = ledger.trusted(store)
    assert good == {"submissions/a.json", "submissions/b.json"} and problems == []
    write_json(store.root / "submissions/a.json", {"status": "accepted", "edited": True})
    good, problems = ledger.trusted(store)
    assert good == {"submissions/b.json"} and "submissions/a.json was changed" in problems[0]
    rows = [json.loads(line) for line in (store.root / "ledger.jsonl").read_text().splitlines()]
    rows[1]["sha256"] = "0" * 64  # rewriting a link breaks the chain from there on
    (store.root / "ledger.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    good, problems = ledger.trusted(store)
    assert "submissions/b.json" not in good and any("broken" in problem for problem in problems)


async def test_slots_bound_work_across_callers_and_follow_the_load(tmp_path):
    limit, running, peak = [2], [0], [0]

    async def work():
        async with slot(tmp_path, "trial", lambda: limit[0]):
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            await asyncio.sleep(0.05)
            running[0] -= 1

    await asyncio.gather(*(work() for _ in range(6)))
    assert peak[0] == 2 and busy(tmp_path, "trial", 2) == 0
    limit[0] = 4
    peak[0] = 0
    await asyncio.gather(*(work() for _ in range(6)))
    assert peak[0] == 4


def test_submissions_are_files_listed_oldest_first(tmp_path):
    store = run_at(tmp_path)
    store.save_submission("b", {"direction": "ops", "task": "t", "status": "rejected", "submitted_at": 1})
    store.save_submission("a", {"direction": "ops", "task": "t", "status": "accepted", "submitted_at": 2})
    assert list(store.submissions()) == ["b", "a"] and store.evaluated() == 2
    assert read_json(store.root / "submissions/a.json")["status"] == "accepted"
