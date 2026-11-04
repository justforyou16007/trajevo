import pytest

from trajevo.agents import deployment as deployment_module
from trajevo.cli import apply_target, dispatch, open_run, parser, release
from trajevo.interfaces.runs import fork
from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import read_json, write_json
from trajevo.production.pipeline import Pipeline
from trajevo.production.prepare import material_digests
from trajevo.core.state import Store
from trajevo.agents.threads import Thread

CONFIG = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})


def args(*argv):
    return parser().parse_args(["start", *argv])


def analysed(tmp_path, name="source"):
    store = Store.create(tmp_path / name, CONFIG, "Audit orders from datasets/", 2)
    work = store.analysis_workspace
    (work / "materials").mkdir(parents=True)
    (work / "materials/orders.csv").write_text("id,total\n1,15\n")
    scenes = [{"id": "s1", "title": "Orders", "prompt": "Audit orders", "materials": ["materials/orders.csv"]}]
    (store.root / "feedback.md").write_text("Order auditing findings")
    store.data.update(scenes=scenes, references={"status": "not_applicable", "reason": "business request"},
                      materials=material_digests(work, scenes), status="producing")
    store.save()
    return store


def test_start_options_are_validated_before_any_work(tmp_path):
    with pytest.raises(ConfigError, match="needs --prompt"):
        open_run(args("--out", str(tmp_path / "new")), CONFIG)
    with pytest.raises(ConfigError, match="needs --rewind-scene"):
        open_run(args("--out", str(tmp_path / "new"), "--prompt", "x", "--reset-workspace"), CONFIG)
    with pytest.raises(ConfigError, match="existing run"):
        open_run(args("--out", str(tmp_path / "new"), "--prompt", "x", "--rewind-scene", "s1"), CONFIG)
    with pytest.raises(ConfigError, match="positive"):
        open_run(args("--out", str(tmp_path / "new"), "--prompt", "x", "--target", "0"), CONFIG)
    store, continuing = open_run(args("--out", str(tmp_path / "run"), "--prompt", "Audit orders"), CONFIG)
    assert not continuing and store.data["target"] is None
    store, continuing = open_run(args("--out", str(tmp_path / "run"), "--target", "3"), CONFIG)
    assert continuing and Store(store.root).data["target"] is None  # nothing is written before the run lock
    apply_target(store, 3)
    assert Store(store.root).data["target"] == 3
    with pytest.raises(ConfigError, match="already has a target"):
        apply_target(Store(store.root), 4)
    with pytest.raises(ConfigError, match="prompt changed"):
        open_run(args("--out", str(tmp_path / "run"), "--prompt", "Something else"), CONFIG)


def test_fork_reuses_the_finished_analysis_without_repeating_it(tmp_path):
    source = analysed(tmp_path)
    forked = fork(source, tmp_path / "fork", CONFIG, 4)
    assert forked.data["status"] == "prepared" and forked.data["target"] == 4
    assert forked.data["scenes"] == source.data["scenes"] and forked.data["prompt"] == source.data["prompt"]
    assert forked.data["forked_from"] == {"id": source.data["id"], "out": str(source.root)}
    assert (forked.analysis_workspace / "materials/orders.csv").read_text() == "id,total\n1,15\n"
    assert (forked.root / "feedback.md").read_text() == "Order auditing findings"
    assert read_json(forked.root / "references/scope.json")["status"] == "not_applicable"
    assert forked.data["actors"] == {} and forked.data["submissions"] == {}


def test_fork_refuses_runs_without_analysis_or_with_changed_materials(tmp_path):
    empty = Store.create(tmp_path / "empty", CONFIG, "Audit orders", 1)
    with pytest.raises(ConfigError, match="no finished analysis"):
        fork(empty, tmp_path / "fork-a", CONFIG, 1)
    source = analysed(tmp_path)
    (source.analysis_workspace / "materials/orders.csv").write_text("tampered")
    with pytest.raises(ConfigError, match="materials changed"):
        fork(source, tmp_path / "fork-b", CONFIG, 1)
    with pytest.raises(ConfigError, match="reuses the source prompt"):
        open_run(args("--out", str(tmp_path / "fork-c"), "--fork-from", str(source.root), "--prompt", "x"), CONFIG)


class Session:
    stops = []
    def __init__(self, store, config, actor_id):
        self.actor = store.data["actors"][actor_id]
    async def stop(self):
        Session.stops.append(self.actor.get("session"))


@pytest.mark.parametrize("reset", [False, True])
async def test_rewinding_a_scene_replaces_its_session_and_keeps_notes_and_evidence(tmp_path, monkeypatch, reset):
    store = analysed(tmp_path)
    work = store.root / "work/s1"
    write_json(work / "notes/events.jsonl.keep", {"kept": True})
    write_json(work / ".trajevo/status.json", {"status": "done"})
    store.data["actors"]["s1"] = {"location": "container", "workspace": str(work), "session": "old", "epoch": 1,
                                  "nudges": 2, "declared": {"status": "done"}, "handoff_complete": True}
    store.data["submissions"]["s1-audit-1"] = {"scene": "s1", "status": "accepted"}
    store.save()
    pipeline, removed = Pipeline(store, CONFIG), []
    async def remove(actor_id):
        removed.append(actor_id)
    async def running(actor_id):
        return True
    monkeypatch.setattr("trajevo.production.pipeline.Paseo", Session)
    monkeypatch.setattr(pipeline.deployment, "author_running", running)
    monkeypatch.setattr(pipeline.deployment, "remove_author", remove)
    Session.stops.clear()
    await pipeline.rewind("s1", reset_workspace=reset)
    actor = store.data["actors"]["s1"]
    assert Session.stops == ["old"] and actor["previous_sessions"] == ["old"] and "session" not in actor
    assert actor["epoch"] == 2 and actor["nudges"] == 0 and "declared" not in actor
    assert store.data["submissions"]["s1-audit-1"]["status"] == "accepted"
    archive = next((store.root / "private/archive").iterdir())
    assert read_json(archive / "status.json") == {"status": "done"} and not (work / ".trajevo/status.json").exists()
    if reset:
        assert removed == ["s1"] and not work.exists() and (archive / "work/notes/events.jsonl.keep").is_file()
        assert "handoff_complete" not in actor
    else:
        assert removed == [] and (work / "notes/events.jsonl.keep").is_file()
    with pytest.raises(ConfigError, match="unknown scene"):
        await pipeline.rewind("s9")


async def test_rewinding_a_finished_run_needs_no_container(tmp_path, monkeypatch):
    store = analysed(tmp_path)
    store.data["actors"]["s1"] = {"location": "container", "workspace": str(store.root / "work/s1"), "session": "old", "epoch": 1}
    store.save()
    pipeline = Pipeline(store, CONFIG)
    async def released(actor_id):
        return False
    monkeypatch.setattr("trajevo.production.pipeline.Paseo", Session)
    monkeypatch.setattr(pipeline.deployment, "author_running", released)
    Session.stops.clear()
    await pipeline.rewind("s1")
    actor = store.data["actors"]["s1"]
    assert Session.stops == [] and actor["epoch"] == 2 and actor["previous_sessions"] == ["old"] and "session" not in actor


@pytest.mark.parametrize("status,removed", [("completed", True), ("incomplete", True), ("budget_exhausted", True),
                                            ("infrastructure_error", True), ("prepared", True), ("stopped", True),
                                            ("interrupted", True), ("waiting_permission", False)])
async def test_a_finished_run_keeps_no_containers_unless_an_author_awaits_an_answer(tmp_path, monkeypatch, status, removed):
    store = analysed(tmp_path)
    store.data["status"] = status
    calls = []
    async def stop(current):
        calls.append(current.root)
    monkeypatch.setattr("trajevo.cli.stop", stop)
    await release(store)
    assert calls == ([store.root] if removed else [])


async def test_a_failed_cleanup_only_warns(tmp_path, monkeypatch, capsys):
    store = analysed(tmp_path)
    async def stop(current):
        raise RuntimeError("docker is gone")
    monkeypatch.setattr("trajevo.cli.stop", stop)
    await release(store)
    assert "docker is gone" in capsys.readouterr().err


@pytest.mark.parametrize("outcome", ["returns", "raises"])
async def test_start_releases_its_containers_after_the_export_and_on_failure(tmp_path, monkeypatch, outcome):
    source = analysed(tmp_path)
    events = []
    async def stop(current):
        events.append("released")
    async def produce(self):
        events.append("produced")
        if outcome == "raises":
            raise RuntimeError("upstream broke")
        self.store.data["status"] = "completed"
        return {"target_reached": True}
    monkeypatch.setattr("trajevo.cli.stop", stop)
    monkeypatch.setattr("trajevo.cli.load_config", lambda path: CONFIG)
    monkeypatch.setattr("trajevo.cli.Pipeline.produce", produce)
    arguments = args("--out", str(source.root))
    if outcome == "raises":
        with pytest.raises(RuntimeError, match="upstream broke"):
            await dispatch(arguments)
    else:
        assert (await dispatch(arguments))["status"] == "completed"
    assert events == ["produced", "released"]


async def test_stopping_releases_containers_even_when_the_host_daemon_is_unreachable(tmp_path, monkeypatch):
    store = analysed(tmp_path)
    calls = []
    async def unreachable(current):
        raise RuntimeError("paseo daemon is down")
    async def docker(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "ps":
            assert f"label=trajevo.run={store.data['id']}" in argv  # finds containers the manifest never recorded
            return f"unrecorded-author trajevo-{store.data['id']}-gateway\n"
        if argv[1] == "network" and argv[2] == "ls":
            return "run-network\n"
        if argv[:2] == ["docker", "stop"] and argv[2] == "unrecorded-author":
            raise TimeoutError("stuck")
        return ""
    monkeypatch.setattr("trajevo.agents.host.stop_analysis", unreachable)
    monkeypatch.setattr("trajevo.agents.deployment.run", docker)
    with pytest.raises(RuntimeError, match="daemon is down.*stuck"):
        await deployment_module.stop(store)
    gateway = f"trajevo-{store.data['id']}-gateway"
    assert ["docker", "stop", gateway] in calls and ["docker", "rm", gateway] in calls  # the rest still go
    # The author is stopped, never removed, and keeps the network it is attached to.
    assert ["docker", "rm", "unrecorded-author"] not in calls and ["docker", "network", "rm", "run-network"] not in calls


async def test_the_next_session_brief_continues_from_notes(tmp_path, monkeypatch):
    store = analysed(tmp_path)
    store.data["actors"]["s1"] = {"workspace": str(store.root / "work/s1"), "epoch": 2, "url": "u", "handoff_complete": True}
    store.save()
    pipeline = Pipeline(store, CONFIG)
    async def author(scene, role):
        return store.data["actors"][scene]
    monkeypatch.setattr(pipeline.deployment, "author", author)
    monkeypatch.setattr("trajevo.production.pipeline.export_run", lambda *args: {"target_reached": False})
    await pipeline._start_authors(store.data["scenes"], {})
    (brief,) = Thread(store.root, "s1").pending()
    assert brief["epoch"] == 2 and "session 2" in brief["body"] and "notes" in brief["body"]
