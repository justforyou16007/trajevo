from pathlib import Path
import sys

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.agents.host import command, setup_host, analysis, stop_analysis
from trajevo.agents.deployment import Deployment
from trajevo.core.fsutil import read_json
from trajevo.core.state import Store


def test_external_executable_needs_no_npm_sdk_or_server(monkeypatch):
    monkeypatch.setattr("trajevo.agents.host.shutil.which", lambda name: "/tools/paseo" if name == "paseo" else None)
    assert command() == ["/tools/paseo"]
    with pytest.raises(ConfigError, match="Paseo CLI not found"):
        command(["missing"])


def test_windows_npm_shim_resolves_only_public_cli(tmp_path, monkeypatch):
    shim = tmp_path / "paseo.cmd"
    cli = tmp_path / "node_modules/@getpaseo/cli/bin/paseo"
    cli.parent.mkdir(parents=True)
    cli.touch()
    monkeypatch.setattr("trajevo.agents.host.shutil.which", lambda name: "node.exe" if name == "node" else str(shim))
    assert command() == ["node.exe", str(cli)]
    cli.unlink()
    with pytest.raises(ConfigError, match="paseo.command"):
        command()


def test_explicit_command_preserves_paths_with_spaces_and_argv():
    assert command([sys.executable, "a path/bin/paseo"]) == [sys.executable, "a path/bin/paseo"]


async def test_setup_only_checks_installed_cli(monkeypatch):
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        return "0.14.0\n"
    monkeypatch.setattr("trajevo.agents.host.run", invoke)
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, paseo={"command": [sys.executable, "cli.js"]})
    assert (await setup_host(config))["version"] == "0.14.0"
    assert calls == [[sys.executable, "cli.js", "--version"]]


async def test_external_daemon_reused_with_per_session_credentials_and_never_stopped(tmp_path, monkeypatch):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="upstream-secret")},
                    paseo={"command": [sys.executable, "cli.js"]})
    store = Store.create(tmp_path / "run", config, "request", 1)
    store.data["services"]["gateway"] = {"port": 12345}
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        return '{"listen":"127.0.0.1:6767","localDaemon":"running","connectedDaemon":"reachable"}'
    monkeypatch.setattr("trajevo.agents.host.run", invoke)
    actor = await analysis(Deployment(store, config))
    assert actor["external"] and actor["url"] == "http://127.0.0.1:6767"
    env = read_json(store.root / "private/analysis-env.json")
    assert env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:12345/")
    assert env["HOME"] == str(store.root / "private/homes/analysis")
    assert "upstream-secret" not in str(env)
    assert not (Path(env["HOME"]) / ".paseo").exists()
    await stop_analysis(store)
    assert len(calls) == 1 and calls[0][2:4] == ["daemon", "status"]


async def test_unresponsive_docker_fails_before_creating_any_services(tmp_path, monkeypatch):
    import asyncio
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    store = Store.create(tmp_path / "run", config, "request", 1)
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 20
        raise asyncio.TimeoutError()
    monkeypatch.setattr("trajevo.agents.deployment.run", invoke)
    with pytest.raises(ConfigError, match="Docker engine is unavailable"):
        await Deployment(store, config).gateway()
    assert len(calls) == 1 and "version" in calls[0] and store.data["services"] == {}


@pytest.mark.parametrize("review", [True, False])
async def test_setup_fetches_the_review_image_only_when_reviews_run(monkeypatch, review):
    from trajevo.agents import deployment
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv[:2])
    async def host(config):
        return {"version": "test"}
    async def image(name):
        return {"Id": "sha256:" + name}
    monkeypatch.setattr("trajevo.agents.deployment.run", invoke)
    monkeypatch.setattr("trajevo.agents.deployment.inspect", image)
    monkeypatch.setattr("trajevo.agents.host.setup_host", host)
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, harbor={"review": review})
    result = await deployment.setup(config)
    assert (["docker", "pull"] in calls) is review and ("review" in result) is review
