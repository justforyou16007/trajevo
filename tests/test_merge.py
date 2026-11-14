import json

import pytest

from conftest import config, run_at
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.data.export import write_manifest
from trajevo.production.merge import merge


def exported(tmp_path, name, tasks):
    """A run whose export holds one trajectory per task: {key: (request, solution steps)}."""
    store = run_at(tmp_path, name=name)
    out = store.root / "export"
    lines = {"sft.jsonl": [], "trajectories.jsonl": [], "rollouts.jsonl": []}
    for key, (request, steps) in tasks.items():
        (out / "tasks" / key).mkdir(parents=True)
        (out / "tasks" / key / "instruction.md").write_text(request, encoding="utf-8")
        write_json(out / "tasks" / key / "solution.json", {"steps": steps})
        meta = {"task": key, "direction": "ops"}
        lines["sft.jsonl"].append({"messages": [], "tools": [], "meta": {**meta, "trajectory_id": f"{name}-{key}"}})
        lines["trajectories.jsonl"].append({"id": f"{name}-{key}", "meta": meta, "segments": []})
        lines["rollouts.jsonl"].append({"meta": meta, "passed": True})
    for file, records in lines.items():
        (out / file).write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    write_manifest(store, out)
    return store


def test_merging_runs_keeps_each_task_once_and_names_its_run(tmp_path):
    step = lambda entry: [{"tool": "ops_update_entry", "arguments": {"entry_id": entry}}]
    exported(tmp_path, "first", {"clear-a": ("Clear the open duplicate debit of the bakery account", step("EX-1"))})
    exported(tmp_path, "second", {"clear-b": ("Reconcile the vendor ledger against last month's statements", step("EX-2")),
                                  "clear-a-again": ("Settle the bakery's duplicate debit in some other words", step("EX-1"))})
    result = merge(tmp_path, "both", ["first", "second"], config())
    out = tmp_path / "exports/both"
    sft = [json.loads(line) for line in (out / "sft.jsonl").open(encoding="utf-8")]
    assert [(r["meta"]["run"], r["meta"]["task"]) for r in sft] == [("first", "clear-a"), ("second", "clear-b")]
    assert result["left_out"] == [{"run": "second", "task": "clear-a-again", "repeats": "first/clear-a",
                                   "why": "the same reference solution"}]
    assert sorted(path.name for path in (out / "tasks").iterdir()) == ["clear-a", "clear-b"]
    manifest = read_json(out / "manifest.json")
    assert [source["run"] for source in manifest["sources"]] == ["first", "second"] and "sft.jsonl" in manifest["files"]


def test_an_export_still_being_written_is_not_merged(tmp_path):
    exported(tmp_path, "first", {"a": ("Clear the duplicate debit", [{"tool": "x"}])})
    second = exported(tmp_path, "second", {"b": ("Reconcile the ledger", [{"tool": "y"}])})
    (second.root / "export/manifest.json").unlink()
    with pytest.raises(ConfigError, match="no manifest"):
        merge(tmp_path, "both", ["first", "second"], config())


def test_merging_rl_runs_keeps_their_rl_files(tmp_path):
    step = lambda entry: [{"tool": "ops_update_entry", "arguments": {"entry_id": entry}}]
    for name, key, request, entry in (("first", "a", "Reconcile the vendor ledger", "EX-1"),
                                      ("second", "b", "Clear the bakery's duplicate debit", "EX-2")):
        store = exported(tmp_path, name, {key: (request, step(entry))})
        out = store.root / "export"
        (out / "rl_tasks.jsonl").write_text(json.dumps({"task": key, "pass_rate": 0.5}) + "\n", encoding="utf-8")
        (out / "rl_rollouts.jsonl").write_text(json.dumps({"task": key, "reward": 1}) + "\n", encoding="utf-8")
        write_manifest(store, out)
    merge(tmp_path, "both", ["first", "second"], config())
    lines = [json.loads(line) for line in (tmp_path / "exports/both/rl_tasks.jsonl").open(encoding="utf-8")]
    assert [(line["run"], line["task"]) for line in lines] == [("first", "a"), ("second", "b")]
    assert len((tmp_path / "exports/both/rl_rollouts.jsonl").read_text(encoding="utf-8").splitlines()) == 2
