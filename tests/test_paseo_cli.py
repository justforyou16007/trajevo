import asyncio
import json
import sys

import pytest

from trajevo.core.config import Config, Endpoint
from trajevo.core.fsutil import write_json
from trajevo.agents.paseo import Paseo
from trajevo.core.process import run
from trajevo.core.state import Store


def session(tmp_path):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")},
                    paseo={"command": [sys.executable, "a path/cli.js"]})
    store = Store.create(tmp_path / "run", config, "request", 1)
    store.data["actors"]["analysis"] = {"location": "host", "role": "analysis", "workspace": str(tmp_path)}
    write_json(store.root / "private/analysis-env.json", {"ANTHROPIC_API_KEY": "scoped-key"})
    return store, config, Paseo(store, config, "analysis")


async def test_cli_json_is_separate_from_stderr_warnings():
    output = await run([sys.executable, "-c", "import sys; print('warning',file=sys.stderr); print('{}')"], separate_stderr=True)
    assert json.loads(output) == {}


async def test_cli_argv_preserves_prompt_and_environment_and_never_launches_twice(tmp_path, monkeypatch):
    store, config, client = session(tmp_path)
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        assert kwargs["separate_stderr"]
        return '{"agentId":"own-session"}'
    monkeypatch.setattr("trajevo.agents.paseo.run", invoke)
    prompt = '--task with spaces; $(never execute)'
    assert await client.start(prompt) is True and client.actor["session"] == "own-session"
    assert calls[0][-2:] == ["--", prompt]
    assert calls[0].index("--json") < calls[0].index("--")
    assert "ANTHROPIC_API_KEY=scoped-key" in calls[0]
    assert store.data["actors"]["analysis"].get("pending_start") is None
    assert await client.start("do not purchase twice") is False
    assert len(calls) == 1


async def test_messages_are_sent_as_files_in_the_agent_view(tmp_path, monkeypatch):
    store, _, client = session(tmp_path)
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        return ""
    monkeypatch.setattr("trajevo.agents.paseo.run", invoke)
    client.actor["session"] = "own-session"
    message = tmp_path / ".trajevo/inbox/00001.md"
    await client.send(message)
    assert calls[-1][-5:] == ["send", "--no-wait", "own-session", "--prompt-file", str(message)]
    assert "--json" not in calls[-1]
    client.actor.update(location="container", container="owned-author", workspace=str(tmp_path))
    await client.send(message)
    assert calls[-1][:6] == ["docker", "exec", "--user", "paseo", "owned-author", "paseo"]
    assert calls[-1][-2:] == ["--prompt-file", "/workspace/.trajevo/inbox/00001.md"]
    await client.send(store.root / "outbox/analysis/inbox/00002.md")  # host-owned, mounted read-only
    assert calls[-1][-2:] == ["--prompt-file", "/workspace/.trajevo/host/inbox/00002.md"]


async def test_launch_label_without_a_session_allows_a_fresh_launch(tmp_path, monkeypatch):
    store, _, client = session(tmp_path)
    calls = []
    async def invoke(action, *args, **kwargs):
        calls.append(action)
        return [] if action == "ls" else {"agentId": "fresh-session"}
    monkeypatch.setattr(client, "command", invoke)
    client.actor["pending_start"] = "launch-that-never-started"
    assert await client.start("brief") is True and client.actor["session"] == "fresh-session"
    assert calls == ["ls", "run"]


async def test_ambiguous_launch_recovers_by_unique_label_without_purchasing_again(tmp_path, monkeypatch):
    store, _, client = session(tmp_path)
    calls = []
    async def invoke(action, *args, **kwargs):
        calls.append((action, args))
        if action == "run":
            raise asyncio.TimeoutError()
        assert action == "ls" and args[0] == "--all" and args[-1].startswith("launch=")
        return [{"id": "recovered-session"}]
    monkeypatch.setattr(client, "command", invoke)
    with pytest.raises(asyncio.TimeoutError):
        await client.start("a task")
    assert store.data["actors"]["analysis"]["pending_start"]
    assert await client.start("same task") is False and client.actor["session"] == "recovered-session"
    assert [item[0] for item in calls] == ["run", "ls"]


async def test_poll_reports_flat_session_state(tmp_path, monkeypatch):
    _, _, client = session(tmp_path)
    client.actor["session"] = "own-session"
    async def invoke(argv, **kwargs):
        return '{"Status":"error","PendingPermissions":["write"],"LastError":"quota"}'
    monkeypatch.setattr("trajevo.agents.paseo.run", invoke)
    assert await client.poll() == {"status": "error", "pending_permissions": ["write"], "last_error": "quota"}


async def test_stop_targets_only_owned_agent_and_logs_are_plain_text(tmp_path, monkeypatch):
    _, _, client = session(tmp_path)
    client.actor["session"] = "own-session"
    client.actor.update(location="container", container="owned-author")
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        if "inspect" in argv:
            return '{"Status":"running"}'
        return 'actual assistant and tool activity' if "logs" in argv else '{}'
    monkeypatch.setattr("trajevo.agents.paseo.run", invoke)
    assert await client.logs() == 'actual assistant and tool activity'
    await client.stop()
    assert calls[-1] == ["docker", "exec", "--user", "paseo", "owned-author", "paseo", "stop", "--json", "own-session"]
    assert "--json" not in calls[0] and all("--all" not in argv for argv in calls)


async def test_an_analysis_started_from_the_desk_is_a_workspace_of_the_desk_project(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from trajevo.agents import host
    store, config, _ = session(tmp_path)
    store.data["desk"] = {"agent": "agent-a", "project": "prj_desk"}
    store.data["actors"].pop("analysis")
    async def daemon(current):
        return {"listen": "127.0.0.1:6767", "serverId": "srv_1", "home": str(tmp_path / "paseo")}
    calls = []
    async def invoke(argv, **kwargs):
        calls.append(argv)
        return '{"workspaceId":"wks_analysis"}' if "workspace" in argv else '{"agentId":"analysis-session"}'
    monkeypatch.setattr(host, "daemon_status", daemon)
    monkeypatch.setattr(host, "run", invoke)
    monkeypatch.setattr("trajevo.agents.paseo.run", invoke)
    deployment = SimpleNamespace(store=store, config=config, model_env=lambda *args, **kwargs: {"ANTHROPIC_API_KEY": "scoped-key"})
    actor = await host.analysis(deployment)
    created = calls[0]
    assert created[created.index("--project") + 1] == "prj_desk" and created[created.index("--path") + 1] == str(store.analysis_workspace)
    assert created[created.index("--title") + 1] == "run · 分析"
    assert actor["paseo_workspace"] == "wks_analysis"
    await host.analysis(deployment)
    assert len(calls) == 1  # one workspace per run
    await Paseo(store, config, "analysis").start("analyse")
    assert calls[-1][calls[-1].index("--workspace") + 1] == "wks_analysis" and "--cwd" not in calls[-1]
