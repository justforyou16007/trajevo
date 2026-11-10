"""2.5: an ended run archived to what is worth keeping, snapshots without bytecode, an export with a
manifest and only the base contexts it uses, nop not bought after a failed reference, legacy worlds."""
import json

from conftest import config, run_at
from test_assignments import accept
from trajevo.core.fsutil import read_jsonl, write_json
from trajevo.core.state import freeze, tree_digest
from trajevo.data.export import export_run
from trajevo.data.trajectory import load_entries
from trajevo.production import ledger
from trajevo.production.archive import archive
from trajevo.production.library import Library


def conversation(turns):
    messages, requests = [], []
    for turn in range(turns):
        messages = [*messages, {"role": "user", "content": f"step {turn}"}, {"role": "assistant", "content": f"ok {turn}"}]
        requests.append({"model": "m", "system": "s" * 400, "messages": list(messages)})
    return requests


def test_an_ended_run_keeps_its_evidence_and_shrinks_its_session_traffic(tmp_path):
    store = run_at(tmp_path)
    private = store.root / "private"
    requests = conversation(30)
    records = private / "records/ops-a001-producer.jsonl"
    records.parent.mkdir(parents=True)
    records.write_text("".join(json.dumps({"seq": n, "ts": n, "request": r, "status": 200}) + "\n"
                               for n, r in enumerate(requests)), encoding="utf-8")
    solver = private / "records/job-solver.jsonl"
    solver.write_text(json.dumps({"seq": 0, "request": requests[0]}) + "\n", encoding="utf-8")
    turn = private / "sessions/ops-a001/turn-001.jsonl"
    turn.parent.mkdir(parents=True)
    turn.write_text(json.dumps({"type": "result", "result": "done"}) + "\n", encoding="utf-8")
    for name in ("homes/ops-a001/.claude", "checks/x"):
        (private / name).mkdir(parents=True)
        (private / name / "f").write_text("x" * 1000, encoding="utf-8")
    store.data["assignments"] = {"ops-a001": {"id": "ops-a001", "direction": "ops", "kind": "derive", "status": "running"}}
    store.save()
    write_json(private / "ops-a001-env.json", {"ANTHROPIC_AUTH_TOKEN": "t"})
    size = records.stat().st_size
    assert archive(store, active=True)["assignments"] == 0 and records.stat().st_size == size  # at work: untouched
    store.update(status="completed")
    size = records.stat().st_size
    solver_bytes = solver.read_bytes()
    result = archive(store, active=False)
    assert records.stat().st_size < size / 5 and [e["request"] for e in load_entries(records)] == requests
    assert solver.read_bytes() == solver_bytes  # export checks solver recordings against their hashes
    assert not (private / "homes").exists() and not (private / "checks").exists()
    assert not (private / "ops-a001-env.json").exists()  # still marked running, but the run has ended
    assert read_jsonl(turn.with_name("turn-001.jsonl.gz"))[0]["result"] == "done" and not turn.exists()
    assert result["private_mb_after"] <= result["private_mb_before"]
    from trajevo.agents.local import transcript
    assert "[turn ended] ok" in transcript(turn.parent)  # the progress page still reads it


def test_a_producing_run_sheds_what_its_ended_assignments_leave(tmp_path):
    from trajevo.data.compact import Recent
    store = run_at(tmp_path)
    private = store.root / "private"
    requests = conversation(20)
    recent, lines = Recent(), []
    for n, request in enumerate(requests[:10]):  # half already stored incrementally by a 2.5 gateway
        stored, delta = recent.compact("x", n, request)
        lines.append({"seq": n, "request": stored, **({"delta": delta} if delta else {})})
    lines += [{"seq": n, "request": request} for n, request in enumerate(requests[10:], 10)]
    for name in ("ops-a001", "ops-a002"):
        (private / "records").mkdir(parents=True, exist_ok=True)
        (private / f"records/{name}-producer.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        (private / f"homes/{name}").mkdir(parents=True)
        write_json(private / f"{name}-env.json", {"ANTHROPIC_AUTH_TOKEN": "t"})
    store.data["status"] = "producing"
    store.data["assignments"] = {"ops-a001": {"id": "ops-a001", "status": "accepted"}, "ops-a002": {"id": "ops-a002", "status": "running"}}
    store.save()
    result = archive(store, active=True)
    assert result["assignments"] == 1 and not result["whole_run"]
    assert not (private / "homes/ops-a001").exists() and (private / "homes/ops-a002").exists()
    assert not (private / "ops-a001-env.json").exists() and (private / "ops-a002-env.json").exists()
    assert [e["request"] for e in load_entries(private / "records/ops-a001-producer.jsonl")] == requests
    assert (private / "records/ops-a001-producer.jsonl").stat().st_size < (private / "records/ops-a002-producer.jsonl").stat().st_size


def test_snapshots_leave_out_bytecode_and_stay_valid_when_it_appears(tmp_path):
    source = tmp_path / "env"
    (source / "servers/__pycache__").mkdir(parents=True)
    (source / "servers/app.py").write_text("print(1)", encoding="utf-8")
    (source / "servers/__pycache__/app.pyc").write_bytes(b"\0")
    digest, frozen = freeze(source, tmp_path / "environments", lambda content: content[:16])
    assert not (frozen / "servers/__pycache__").exists()
    (frozen / "servers/__pycache__").mkdir()  # a trial ran the frozen copy
    (frozen / "servers/__pycache__/app.pyc").write_bytes(b"\1")
    assert freeze(source, tmp_path / "environments", lambda content: content[:16])[0] == digest
    assert tree_digest(frozen, ("__pycache__",)) == digest


def test_the_export_carries_a_manifest_of_its_files(tmp_path):
    store = run_at(tmp_path)
    (store.root / "export/bases/oldbase00000").mkdir(parents=True)
    export_run(store, config())
    manifest = json.loads((store.root / "export/manifest.json").read_text(encoding="utf-8"))
    assert manifest["run"] == "run" and "summary.json" in manifest["files"] and manifest["installed_harness_sha256"]
    assert not (store.root / "export/bases/oldbase00000").exists()  # no record uses it


def test_seeds_are_marked_when_handed_in_and_counted_by_the_mark(tmp_path):
    from trajevo.production import assignments as planner
    store = run_at(tmp_path)
    key = accept(store, "ops", "seed", at=1)
    item = store.submission(key)
    store.save_submission(key, {**item, "seed": "task:earlier"})
    ledger.record(store, key, "submission", store.root / "submissions" / f"{key}.json")
    assert planner.made(store, planner.pool(store)["ops"]) == []


def test_a_legacy_environment_becomes_an_outdated_world(tmp_path):
    source = tmp_path / ".trajevo/environments/cards@1"
    (source / "servers").mkdir(parents=True)
    write_json(source / "environment.json", {"servers": []})
    (source / "README.md").write_text("A card desk.", encoding="utf-8")
    library = Library(tmp_path)
    assert library.add_world(source, "legacy--cards", "from 1.x")["added"] == {"worlds": 1}
    (row,) = library.listing()
    assert row["id"] == "world:legacy--cards" and "before TrajEvo 2.2" in row["outdated"] and row["note"] == "from 1.x"
    library.usable("world:legacy--cards")
    assert (library.path("world:legacy--cards") / "README.md").is_file()


async def test_doing_nothing_is_not_bought_when_the_reference_fails(tmp_path, monkeypatch):
    from trajevo.production.submit import Submission
    store = run_at(tmp_path)
    submission = Submission(store, config())
    bought = []

    async def nothing(*args, **kwargs):
        return None

    async def trial(key, name, *args):
        bought.append(name)
        return {"graded": True, "passed": False}
    monkeypatch.setattr(submission, "gateway", nothing)
    monkeypatch.setattr(submission.trials, "trial", trial)
    monkeypatch.setattr("trajevo.production.submit.review", lambda *args: nothing())
    monkeypatch.setattr(submission.config.review, "enabled", False)
    monkeypatch.setattr("trajevo.production.submit.check_harness_task", lambda *args: {"passed": True, "reasons": []})
    monkeypatch.setattr("trajevo.production.submit.siblings", lambda *args: {"passed": True})
    monkeypatch.setattr("trajevo.production.submit.references.index", lambda *args: None)
    task = store.root / "tasks/k"
    task.mkdir(parents=True)
    result = await submission.evaluate("k", task, "harness", {"environment_dir": tmp_path, "environment": {},
                                                             "settings": {"mode": "tool_calling"}}, {})
    assert bought == ["oracle"] and result["status"] == "rejected" and "nop" not in result
