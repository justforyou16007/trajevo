from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from trajevo.cli import dispatch, parser
from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.core.fsutil import write_json
from trajevo.production.prepare import handoff_author, material_digests, material_paths
from trajevo.core.process import process_alive
from trajevo.core.state import Store


def handoff_fixture(tmp_path):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="private-key-for-host-tests")})
    store = Store.create(tmp_path / "run", config, "Audit orders", 1)
    work = store.root / "work/analysis"
    (work / "materials").mkdir(parents=True)
    (work / "materials/orders.csv").write_text("id,amount\none,15\n")
    (work / "references/texts").mkdir(parents=True)
    (work / "references/texts/original.txt").write_text("Private reference answer never sent to authors")
    (store.root / "feedback.md").write_text("Audit order totals from the supplied business records")
    scene = {"id": "s1", "materials": ["materials/orders.csv"]}
    store.data["materials"] = material_digests(work, [scene])
    author = store.root / "work/s1"
    author.mkdir()
    actor = {"workspace": str(author)}
    store.data["actors"]["s1"] = actor
    store.save()
    return store, config, scene, actor


def test_only_selected_business_materials_and_feedback_reach_author(tmp_path):
    store, config, scene, actor = handoff_fixture(tmp_path)
    handoff_author(store, config, scene, actor)
    work = Path(actor["workspace"])
    assert (work / "materials/orders.csv").read_text() == "id,amount\none,15\n"
    assert (work / "feedback.md").is_file()
    assert not (work / "references").exists()
    (work / "materials/orders.csv").write_text("author's persistent revision")
    handoff_author(store, config, scene, actor)
    assert (work / "materials/orders.csv").read_text() == "author's persistent revision"


def test_changed_handoff_material_is_not_silently_substituted(tmp_path):
    store, config, scene, actor = handoff_fixture(tmp_path)
    (store.root / "work/analysis/materials/orders.csv").write_text("changed after analysis")
    with pytest.raises(ConfigError, match="changed after preparation"):
        handoff_author(store, config, scene, actor)
    assert not (Path(actor["workspace"]) / "materials").exists()


def test_handoff_cannot_copy_execution_credentials(tmp_path):
    store, config, scene, actor = handoff_fixture(tmp_path)
    (store.root / "feedback.md").write_text("accidental private-key-for-host-tests")
    with pytest.raises(ConfigError, match="credential"):
        handoff_author(store, config, scene, actor)
    assert not actor.get("handoff_complete")
    write_json(store.root / "private/analysis-connection.json", {"password":"private-paseo-password"})
    (store.root / "feedback.md").write_text("accidental private-paseo-password")
    with pytest.raises(ConfigError, match="credential"):
        handoff_author(store, config, scene, actor)


@pytest.mark.parametrize("value", ["references/texts/original.txt", "materials/../references/texts/original.txt", "../private/access.json", "D:/data/input.csv"])
def test_material_selection_cannot_expose_other_host_files(tmp_path, value):
    store, _, scene, _ = handoff_fixture(tmp_path)
    scene["materials"] = [value]
    with pytest.raises(ValueError):
        material_paths(store.root / "work/analysis", scene)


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
