"""The desk: its directory and permission rules, its gateway and its registration in Paseo."""
import json

import pytest

from trajevo.core.config import ConfigError, load_config
from trajevo.core.fsutil import read_json, write_json
from trajevo.interfaces import desk as desk_module
from trajevo.interfaces.desk import link, merge_provider, settings, setup_desk, trajevo_command


@pytest.fixture
def project(tmp_path):
    config = tmp_path / "project/configs/local.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n"
                      f"desk:\n  home: {(tmp_path / 'desk').as_posix()}\n  title: trajevo-desk\n", encoding="utf-8")
    return tmp_path / "project", config


def test_every_tool_runs_without_a_prompt_and_nothing_is_denied(project):
    root, config = project
    rules = settings(root, config)
    assert set(rules["permissions"]["allow"]) == set(desk_module.BUILT_IN) and "Skill" in rules["permissions"]["allow"]
    assert "ask" not in rules["permissions"] and "deny" not in rules["permissions"]
    assert rules["env"] == {"TRAJEVO_PROJECT": str(root), "TRAJEVO_CONFIG": str(config)}
    assert trajevo_command().endswith('" -m trajevo.cli')


class FakePaseo:
    """The host Paseo's projects and workspaces, as its CLI reports them."""
    def __init__(self):
        self.projects, self.workspaces, self.calls = [], [], []

    async def __call__(self, *args, json_output=True):
        self.calls.append(args)
        if args[:2] == ("project", "ls"):
            return self.projects
        if args[:2] == ("project", "create"):
            self.projects.append({"projectId": "prj_1", "name": "desk", "kind": "non_git", "path": args[2]})
            return {}
        if args[:2] == ("project", "rename"):
            self.projects[0]["name"] = args[3]
            return ""
        if args[:2] == ("workspace", "ls"):
            return [{**item, "project": self.projects[0]["name"]} for item in self.workspaces]
        if args[:2] == ("workspace", "create"):
            path = args[args.index("--path") + 1]
            self.workspaces.append({"workspaceId": f"wks_{len(self.workspaces) + 1}", "cwd": path})
            return self.workspaces[-1]
        if args == ("reload",):
            return "reloaded"
        raise AssertionError(args)


@pytest.fixture
def paseo(project, tmp_path, monkeypatch):
    fake = FakePaseo()
    async def gateway(self):
        self.store.data["services"]["gateway"] = {"port": 18100}
        self.store.save()
        return {}
    async def daemon(config):
        return {"listen": "127.0.0.1:6767", "serverId": "srv_test", "home": str(tmp_path / "paseo-home")}
    monkeypatch.setattr("trajevo.agents.deployment.Deployment.gateway", gateway)
    monkeypatch.setattr("trajevo.interfaces.desk.daemon_status", daemon)
    monkeypatch.setattr("trajevo.interfaces.desk.PaseoCli", lambda config: fake)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "operator-claude"))  # never the real Claude state
    return fake


async def test_setup_writes_the_desk_and_registers_it_once(project, paseo, tmp_path):
    root, config_path = project
    config = load_config(config_path)
    paseo_config = tmp_path / "paseo-home/config.json"
    write_json(paseo_config, {"daemon": {"listen": "127.0.0.1:6767"},
                              "agents": {"providers": {"mine": {"extends": "codex", "label": "Mine"}}}})
    result = await setup_desk(root, config_path, config)
    home = tmp_path / "desk"
    assert result == {"desk": str(home), "project": "trajevo-desk", "link": "http://127.0.0.1:6767/h/srv_test/workspace/wks_1"}
    assert (home / "CLAUDE.md").read_text(encoding="utf-8").startswith("# TrajEvo desk")
    assert "-m trajevo.cli" in (home / "CLAUDE.md").read_text(encoding="utf-8")
    for skill in desk_module.DESK_SKILLS:
        assert (home / ".claude/skills" / skill / "SKILL.md").is_file()
    directory = read_json(home / ".claude/settings.json")
    assert directory["permissions"] == settings()["permissions"]
    assert directory["env"]["TRAJEVO_PROJECT"] == str(root.resolve())
    # Any Claude conversation here uses the desk's gateway, whatever provider Paseo picked for it.
    assert directory["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18100/r/desk/agent/desk"
    assert directory["env"]["ANTHROPIC_AUTH_TOKEN"] == directory["env"]["ANTHROPIC_API_KEY"]
    assert "example-private-model-key" not in json.dumps(directory)
    state = read_json(tmp_path / "operator-claude/.claude.json")
    assert state["projects"][home.as_posix()]["hasTrustDialogAccepted"] is True
    assert read_json(home / ".trajevo/claude/settings.json") == settings(root.resolve(), config_path.resolve())
    assert not (home / ".mcp.json").exists()
    saved = read_json(paseo_config)
    assert saved["daemon"] == {"listen": "127.0.0.1:6767"} and saved["agents"]["providers"]["mine"]["label"] == "Mine"
    entry = saved["agents"]["providers"]["trajevo"]
    assert entry["extends"] == "claude" and entry["label"] == "TrajEvo" and "disallowedTools" not in entry
    assert entry["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18100/r/desk/agent/desk"
    assert entry["env"]["CLAUDE_CONFIG_DIR"] == str(home / ".trajevo/claude")
    assert entry["env"]["TRAJEVO_CONFIG"] == str(config_path.resolve())
    assert entry["models"][0]["id"] == config.role("desk").model
    # The provider holds a token for the desk's own gateway, never the upstream key.
    assert "example-private-model-key" not in json.dumps(saved)
    assert (tmp_path / "paseo-home/config.json.bak").is_file() and ("reload",) in paseo.calls
    assert paseo.projects[0]["name"] == "trajevo-desk"
    paseo.calls.clear()
    paseo.workspaces.insert(0, {"workspaceId": "wks_0", "cwd": str(home)})  # another conversation, listed first
    assert (await setup_desk(root, config_path, config))["link"].endswith("/workspace/wks_1")
    assert [call[:2] for call in paseo.calls] == [("reload",), ("project", "ls"), ("workspace", "ls")]  # nothing new
    assert len(paseo.workspaces) == 2 and link(config).endswith("wks_1")


async def test_the_desk_lives_outside_any_repository(project, paseo, tmp_path):
    root, config_path = project
    (tmp_path / ".git").mkdir()
    with pytest.raises(ConfigError, match="inside the git repository"):
        await setup_desk(root, config_path, load_config(config_path))
    assert not (tmp_path / "desk").exists() and paseo.calls == []


async def test_a_desk_is_not_taken_over_by_another_project_or_desk(project, paseo, tmp_path):
    root, config_path = project
    await setup_desk(root, config_path, load_config(config_path))
    other = tmp_path / "other-project"
    other.mkdir()
    with pytest.raises(ConfigError, match="serves the project"):
        await setup_desk(other, config_path, load_config(config_path))
    second = tmp_path / "second.yaml"
    second.write_text(config_path.read_text(encoding="utf-8").replace("/desk\n", "/desk-2\n").replace(
        (tmp_path / "desk").as_posix(), (tmp_path / "desk-2").as_posix()), encoding="utf-8")
    with pytest.raises(ConfigError, match="belongs to the desk at"):
        await setup_desk(other, second, load_config(second))
    assert not (tmp_path / "desk-2").exists()


def test_trusting_the_directory_keeps_the_rest_of_the_claude_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    write_json(tmp_path / ".claude.json", {"userID": "me", "projects": {"D:/other": {"allowedTools": ["x"]}}})
    desk_module.trust_directory(tmp_path / "desk")
    state = read_json(tmp_path / ".claude.json")
    assert state["userID"] == "me" and state["projects"]["D:/other"] == {"allowedTools": ["x"]}
    assert state["projects"][(tmp_path / "desk").as_posix()] == {"hasTrustDialogAccepted": True}
    before = (tmp_path / ".claude.json").stat().st_mtime_ns
    desk_module.trust_directory(tmp_path / "desk")
    assert (tmp_path / ".claude.json").stat().st_mtime_ns == before  # already trusted: not rewritten


def test_the_provider_merge_changes_only_its_own_entry(tmp_path):
    entry = {"extends": "claude", "label": "TrajEvo"}
    assert merge_provider(tmp_path, entry)  # no config yet
    assert read_json(tmp_path / "config.json") == {"agents": {"providers": {"trajevo": entry}}}
    assert not merge_provider(tmp_path, entry) and not (tmp_path / "config.json.bak").exists()


def test_without_setup_there_is_no_link(project):
    assert link(load_config(project[1])) is None


async def test_the_desk_gateway_keeps_one_port_across_restarts(project, monkeypatch):
    from trajevo.agents.deployment import GATEWAY_IMAGE, Deployment
    from trajevo.interfaces.desk import desk_store
    config = load_config(project[1])
    store = desk_store(config)
    calls, containers = [], {}

    def item(argv):
        port = argv[argv.index("-p") + 1].split(":")[1]
        mounts = [{"Destination": value.split("target=")[1].split(",")[0]}
                  for flag, value in zip(argv, argv[1:]) if flag == "--mount"]
        return {"Config": {"Labels": {"trajevo.run": store.data["id"]}}, "State": {"Running": True}, "Image": "sha256:gw",
                "Mounts": mounts,
                "HostConfig": {"PortBindings": {"8100/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]}},
                "NetworkSettings": {"Ports": {"8100/tcp": [{"HostPort": port or "40001"}]}}}
    async def run(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "run":
            containers[argv[argv.index("--name") + 1]] = item(argv)
        if argv[1] == "rm":
            containers.pop(argv[-1])
        return ""
    async def inspect(name):
        return containers.get(name) or ({"network": True} if name.endswith(store.data["id"]) else None)
    async def ready(self, url):
        return None
    monkeypatch.setattr("trajevo.agents.deployment.run", run)
    monkeypatch.setattr("trajevo.agents.deployment.inspect", inspect)
    monkeypatch.setattr(Deployment, "ready", ready)
    name = f"trajevo-{store.data['id']}-gateway"
    # A container published on port 0, as an earlier version created it: Docker would move it at restart.
    containers[name] = item(["-p", "127.0.0.1::8100"])
    store.data["services"]["gateway"] = {"port": 36919}
    service = await Deployment(store, config, persistent=True, roles=("desk",)).gateway()
    assert set(read_json(store.layout.gateway_config / "gateway.json")["endpoints"]) == {"desk"}  # other roles never restart it
    started = next(argv for argv in calls if argv[1] == "run")
    assert ["docker", "rm", "-f", name] in calls and "unless-stopped" in started
    assert "127.0.0.1:36919:8100" in started and service["port"] == 36919  # the port the provider names
    fresh = desk_store(load_config(project[1]))
    fresh.data["services"].pop("gateway")
    containers.clear()
    service = await Deployment(fresh, config, persistent=True).gateway()
    assert service["port"] > 0 and f"127.0.0.1:{service['port']}:8100" in calls[-1]  # chosen once, then kept
    kept = service["port"]
    fresh_name = f"trajevo-{fresh.data['id']}-gateway"
    calls.clear()
    await Deployment(fresh, config, persistent=True).gateway()
    assert not [argv for argv in calls if argv[1] in ("rm", "run")]  # nothing changed: it keeps running
    async def rebuilt(name):
        return {"Id": "sha256:rebuilt"} if name == GATEWAY_IMAGE else await inspect(name)
    monkeypatch.setattr("trajevo.agents.deployment.inspect", rebuilt)
    service = await Deployment(fresh, config, persistent=True).gateway()
    assert ["docker", "rm", "-f", fresh_name] in calls and service["port"] == kept  # a rebuilt image takes over, same port
    monkeypatch.setattr("trajevo.agents.deployment.inspect", inspect)
    containers[fresh_name]["Mounts"] = [{"Destination": "/config"}, {"Destination": "/records"}]  # an earlier layout
    calls.clear()
    service = await Deployment(fresh, config, persistent=True).gateway()
    started = next(argv for argv in calls if argv[1] == "run")
    assert ["docker", "rm", "-f", fresh_name] in calls and service["port"] == kept
    assert "type=bind,source=" + str(fresh.layout.trial_calls) + ",target=/records/trials" in started


def test_the_run_report_says_how_the_models_passing_tries_work():
    from trajevo.interfaces.digest import style
    tries = lambda reasoning, calls: [{"passed": True, "assistant_turns": 10, "reasoning_chars": reasoning, "agent_tool_calls": calls},
                                      {"passed": False, "assistant_turns": 50, "reasoning_chars": 99999, "agent_tool_calls": 50}]
    accepted = [{"direction": "ops", "attempts": tries(17000, 28)}, {"direction": "ops", "attempts": tries(3000, 20)}]
    assert style(accepted, "ops") == "passing tries: 1000 characters of reasoning a reply, 24 tool calls a try"
    assert style(accepted, "other") == ""


def test_prune_checks_skips_actively_locked_directories(tmp_path):
    import os
    from filelock import FileLock
    from trajevo.cli import _prune_checks
    checks = tmp_path / "checks"
    checks.mkdir()
    locked_dir = checks / "d-000"
    locked_dir.mkdir()
    lock = FileLock(str(locked_dir / ".active.lock"), timeout=0)
    lock.acquire()
    try:
        for i in range(1, 12):
            d = checks / f"d-{i:03}"
            d.mkdir()
            (d / "x.txt").write_text("ok", encoding="utf-8")
            os.utime(d, (1000 + i, 1000 + i))
        os.utime(locked_dir, (500, 500))  # oldest mtime, yet actively held
        _prune_checks(checks, keep=4)
        assert locked_dir.is_dir()  # protected despite being oldest
        assert len([p for p in checks.iterdir() if p.is_dir()]) == 5  # 4 newest + 1 active
    finally:
        lock.release()


def test_digest_reports_unknown_demand_when_demand_fails(tmp_path, monkeypatch):
    from conftest import config, run_at
    from trajevo.interfaces import digest
    store = run_at(tmp_path, directions=[{"id": "a", "title": "A", "brief": "b", "count": 2}])
    monkeypatch.setattr(digest, "demand", lambda s, c: (_ for _ in ()).throw(RuntimeError("boom")))
    text = digest.report(store, config(), 0, {})
    assert "could not be counted" in text
    assert "waiting assignments could not be measured" in text
    assert "every assignment that can start has a place" not in text
