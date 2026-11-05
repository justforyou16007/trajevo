from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from trajevo.cli import dispatch, parser
from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import write_json
from trajevo.production.prepare import handoff_author
from trajevo.core.process import process_alive
from trajevo.core.state import Store


def handoff_fixture(tmp_path):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="private-key-for-host-tests")})
    store = Store.create(tmp_path / "run", config, "Audit orders", 1)
    supplied = tmp_path / "operator/orders.csv"
    supplied.parent.mkdir(parents=True)
    supplied.write_text("id,amount\none,15\n")
    reference = tmp_path / "operator/benchmark.jsonl"
    reference.write_text('{"question": "private reference answer never sent to authors"}')
    (store.root / "feedback.md").write_text("Audit order totals from the supplied business records")
    store.data["inputs"] = [{"path": str(supplied), "role": "material"}, {"path": str(reference), "role": "reference"}]
    store.data["references"] = {"status": "not_applicable", "reason": "business request"}
    store.save()
    scene = {"id": "s1", "title": "Orders", "prompt": "Audit orders", "form": "final_answer",
             "sources": [{"kind": "file", "path": str(supplied)}]}
    from trajevo.production.prepare import plan_scenes
    (scene,) = plan_scenes(store, config, [scene])
    author = store.root / "work/s1"
    author.mkdir(parents=True)
    actor = {"workspace": str(author)}
    store.data["actors"]["s1"] = actor
    store.save()
    return store, config, scene, actor, supplied, reference


def test_authors_get_the_operator_files_their_scene_names_unchanged(tmp_path):
    store, config, scene, actor, supplied, _ = handoff_fixture(tmp_path)
    handoff_author(store, config, scene, actor)
    work = Path(actor["workspace"])
    assert (work / "sources/orders.csv").read_text() == "id,amount\none,15\n"
    assert (work / "feedback.md").is_file() and not (work / "materials").exists()  # the author curates its own
    (work / "sources/orders.csv").write_text("author's own copy")
    handoff_author(store, config, scene, actor)
    assert (work / "sources/orders.csv").read_text() == "author's own copy"  # handed over once


def test_a_changed_source_is_not_silently_handed_over(tmp_path):
    store, config, scene, actor, supplied, _ = handoff_fixture(tmp_path)
    supplied.write_text("changed after planning")
    with pytest.raises(ConfigError, match="changed after the scenes were planned"):
        handoff_author(store, config, scene, actor)
    assert not (Path(actor["workspace"]) / "sources").exists()


def test_handoff_cannot_copy_execution_credentials(tmp_path):
    store, config, scene, actor, _, _ = handoff_fixture(tmp_path)
    (store.root / "feedback.md").write_text("accidental private-key-for-host-tests")
    with pytest.raises(ConfigError, match="credential"):
        handoff_author(store, config, scene, actor)
    assert not actor.get("handoff_complete")
    write_json(store.root / "private/analysis-connection.json", {"password":"private-paseo-password"})
    (store.root / "feedback.md").write_text("accidental private-paseo-password")
    with pytest.raises(ConfigError, match="credential"):
        handoff_author(store, config, scene, actor)


def test_scenes_may_only_name_inputs_the_analysis_classified_as_material(tmp_path):
    from trajevo.production.prepare import plan_scenes
    store, config, scene, _, _, reference = handoff_fixture(tmp_path)
    for sources, message in (([{"kind": "file", "path": str(reference)}], "not an input the analysis classified as material"),
                             ([{"kind": "file", "path": str(tmp_path / "elsewhere.csv")}], "not an input"),
                             ([{"kind": "link", "url": "file:///etc/passwd"}], "a source is"),
                             ([{"kind": "public", "description": "Open government budget data"}], None)):
        attempt = {**scene, "sources": sources}
        if message:
            with pytest.raises(ConfigError, match=message):
                plan_scenes(store, config, [attempt])
        else:
            assert plan_scenes(store, config, [attempt])[0]["sources"] == sources
    with pytest.raises(ConfigError, match="form must be one of"):
        plan_scenes(store, config, [{**scene, "form": "essay"}])


def test_process_liveness_probe_never_terminates_the_process():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert process_alive(child.pid)
        assert process_alive(child.pid)
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert not process_alive(child.pid)


async def test_start_without_target_runs_only_host_analysis(tmp_path, monkeypatch):
    file = tmp_path / "local.yaml"
    file.write_text("endpoints: {main: {upstream: 'https://example.invalid'}}")
    calls = []
    async def gateway(deployment):
        calls.append("gateway")
    async def forbidden(*args):
        pytest.fail("analysis must not start Harbor or an author container")
    async def analysis(store, config, deployment):
        calls.append("host-analysis")
        (store.root / "feedback.md").write_text("Order audit")
        store.data["status"] = "prepared"
        store.save()
        return True
    monkeypatch.setattr("trajevo.agents.deployment.Deployment.gateway", gateway)
    monkeypatch.setattr("trajevo.agents.deployment.Deployment.author", forbidden)
    monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.preflight", forbidden)
    monkeypatch.setattr("trajevo.cli.prepare", analysis)
    start = ["start", "--config", str(file), "--out", str(tmp_path / "run")]
    result = await dispatch(parser().parse_args([*start, "--prompt", "Audit orders"]))
    assert result["status"] == "prepared" and calls == ["gateway", "host-analysis"]
    # A partially completed analysis continues with the same command and no target.
    store = Store(tmp_path / "run")
    store.data["status"] = "interrupted"
    store.save()
    result = await dispatch(parser().parse_args(start))
    assert result["status"] == "prepared" and calls == ["gateway", "host-analysis"] * 2
