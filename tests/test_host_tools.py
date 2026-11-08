import sys

import pytest

from trajevo.core.config import Config, ConfigError, Endpoint
from trajevo.agents.host import command, host_session, setup_host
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


async def test_a_producer_session_gets_gateway_tokens_only_and_a_home_of_its_own(tmp_path, monkeypatch):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid", api_key="upstream-secret")})
    store = Store.create(tmp_path / "runs/r", config, "request")
    store.data["services"]["gateway"] = {"port": 12345}

    async def unexpected(*args, **kwargs):
        raise AssertionError("a producer session needs no Paseo")

    monkeypatch.setattr("trajevo.agents.host.run", unexpected)
    work = store.root / "work/ledger/ledger-a001"
    actor = await host_session(Deployment(store, config), "ledger-a001", "producer", ("produce",), "ledger-a001-producer", work,
                               "r · ledger-a001", {"TRAJEVO_DIRECTION": "ledger"})
    assert actor["location"] == "local" and actor["workspace"] == str(work) and "url" not in actor
    env = read_json(store.root / "private/ledger-a001-env.json")
    assert env["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:12345/r/ledger-a001-producer/agent/producer")
    home = store.root / "private/homes/ledger-a001"
    assert env["HOME"] == str(home) and env["CLAUDE_CONFIG_DIR"] == str(home / ".claude") and env["TRAJEVO_DIRECTION"] == "ledger"
    assert "upstream-secret" not in str(env)  # the session reaches the model through the gateway only
    assert (work / ".claude/skills/produce/SKILL.md").is_file()


async def test_unresponsive_docker_fails_before_creating_any_services(tmp_path, monkeypatch):
    import asyncio
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    store = Store.create(tmp_path / "run", config, "request")
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        assert kwargs["timeout"] == 20
        raise asyncio.TimeoutError()
    monkeypatch.setattr("trajevo.agents.deployment.run", invoke)
    with pytest.raises(ConfigError, match="Docker engine is unavailable"):
        await Deployment(store, config).gateway()
    assert len(calls) == 1 and "version" in calls[0] and store.data["services"] == {}


async def test_setup_builds_the_runtime_and_gateway_images(monkeypatch):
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
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})
    result = await deployment.setup(config)
    assert calls == [["docker", "build"], ["docker", "build"]] and set(result) == {"host_paseo", "runtime", "gateway"}
