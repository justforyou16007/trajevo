"""The desk: its workspace and permission rules, run events and their delivery."""
import json

import pytest

from trajevo.interfaces import desk as desk_module
from trajevo.core.config import load_config
from trajevo.interfaces.desk import Watcher, deliver_events, mcp_servers, prepare_desk, settings
from trajevo.core.fsutil import write_json
from trajevo.interfaces.mcp import Desk, PAID, handle
from trajevo.core.state import Store
from trajevo.agents.threads import Thread


@pytest.fixture
def project(tmp_path):
    config = tmp_path / "configs/local.yaml"
    config.parent.mkdir()
    config.write_text('endpoints:\n  main:\n    upstream: https://example.invalid\n    api_key: example-private-model-key\n')
    return tmp_path, config


def test_paid_tools_ask_and_nothing_outside_the_tools_is_allowed(project):
    rules = settings()["permissions"]
    assert sorted(name.rsplit("__", 1)[1] for name in rules["ask"]) == sorted(PAID)
    assert "mcp__trajevo__request_analysis" in rules["allow"] and "mcp__trajevo__start_production" not in rules["allow"]
    assert {"Bash", "Read", "Glob", "Grep", "Write", "Edit", "WebFetch", "Task"} <= set(rules["deny"])
    assert not [rule for rule in rules["allow"] if rule.split("(")[0] in rules["deny"]]  # deny wins; nothing re-opens it
    assert rules["disableBypassPermissionsMode"] == "disable" and rules["defaultMode"] == "default"
    root, config = project
    server = mcp_servers(root, config)["mcpServers"]["trajevo"]
    assert server["type"] == "stdio" and server["args"][-4:] == ["--project", str(root), "--config", str(config)]



def run_at(root, config, name="orders"):
    store = Store.create(root / "runs" / name, load_config(config), "Audit pending orders", None)
    store.data["scenes"] = [{"id": "s1", "title": "Order audit"}]
    store.save()
    return store


def test_run_changes_become_events_once_and_redacted(project):
    root, config = project
    store = run_at(root, config)
    watcher = Watcher(root)
    assert watcher.scan() == []  # the first scan records history, it is not news
    store.data["status"] = "prepared"
    store.save()
    (event,) = watcher.scan()
    assert event["kind"] == "analysis_finished" and "Order audit" in event["text"] and event["seq"] == 1
    assert watcher.scan() == []
    write_json(store.root / "private/access.json", {"author": "issued-gateway-token"})
    store.data["submissions"]["k1"] = {"scene": "s1", "task": "tasks/audit", "status": "rejected", "evaluation": {"nop": {"passed": True}}}
    store.data["actors"]["s1"] = {"declared": {"status": "blocked", "note": "may I print issued-gateway-token?"}}
    store.data.update(status="incomplete", target=1)
    store.save()
    kinds = {e["kind"]: e for e in watcher.scan()}
    assert set(kinds) == {"run_ended", "task_rejected", "author_question"}
    assert "nop passed" in kinds["task_rejected"]["text"] and "[redacted]" in kinds["author_question"]["text"]
    assert "issued-gateway-token" not in json.dumps(kinds)
    later = run_at(root, config, "later")  # a run created while the desk was closed is news when it is analysed
    later.data["status"] = "prepared"
    later.save()
    (event,) = watcher.scan()
    assert event["text"].startswith("later: analysis finished") and event["seq"] == 5
    desk = Desk(root, config)
    seen = json.loads(handle(desk, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": "events", "arguments": {}}})["result"]["content"][0]["text"])
    assert [e["seq"] for e in seen["events"]] == [1, 2, 3, 4, 5]


class Client:
    def __init__(self, status):
        self.status, self.sent = status, []
    def agent_path(self, path):
        return str(path)
    async def poll(self):
        return {"status": self.status, "pending_permissions": [], "last_error": None}
    async def start(self, prompt):
        return False
    async def send(self, path):
        self.sent.append(path.read_text(encoding="utf-8"))


async def test_events_reach_the_desk_only_while_it_is_idle_and_survive_a_crash(project, monkeypatch):
    root, config = project
    store = Store.create(root / ".trajevo/desk/agent", load_config(config), "TrajEvo desk", None)
    store.data["actors"]["desk"] = {"location": "host", "session": "desk-session", "workspace": str(root)}
    store.save()
    watcher = Watcher(root)
    journal = root / ".trajevo/desk/events.jsonl"
    # Events written just before a crash, with no notification queued: the journal alone drives delivery.
    journal.write_text("".join(json.dumps({"seq": n, "text": f"orders: event {n}"}) + "\n" for n in range(1, 13)) + '{"seq": 13, "te',
                       encoding="utf-8")
    busy = Client("running")
    await deliver_events(store, busy, watcher)
    assert busy.sent == [] and Thread(store.root, "desk").pending() == []  # nothing is decided while it works
    idle = Client("idle")
    await deliver_events(store, idle, watcher)
    (message,) = idle.sent
    assert "12 new TrajEvo event(s)" in message and "(+2 more)" in message and "`events`" in message
    assert Thread(store.root, "desk").pending() == [] and store.data["actors"]["desk"]["notified_seq"] == 12
    await deliver_events(store, idle, watcher)
    assert len(idle.sent) == 1  # announced once
    with journal.open("a", encoding="utf-8") as fh:
        fh.write("\n" + json.dumps({"seq": 13, "text": "orders: run ended"}) + "\n")
    write_json(root / ".trajevo/desk/events-ack.json", {"seq": 13})  # the desk already fetched it with `events`
    await deliver_events(store, idle, watcher)
    assert len(idle.sent) == 1


async def test_a_second_desk_process_touches_nothing(project, monkeypatch):
    from filelock import FileLock
    from trajevo.core.config import ConfigError
    from trajevo.interfaces.desk import run_desk
    root, config = project
    (root / ".trajevo/desk").mkdir(parents=True)
    async def prepare(*args):
        pytest.fail("a second desk must not prepare or clean up the first one's resources")
    monkeypatch.setattr("trajevo.interfaces.desk.prepare_desk", prepare)
    with FileLock(str(root / ".trajevo/desk/desk.lock")):
        with pytest.raises(ConfigError, match="already open"):
            await run_desk(root, config, open_browser=False)


async def test_preparing_the_desk_writes_its_tools_role_and_rules(project, monkeypatch):
    root, config = project
    async def gateway(self):
        self.store.data["services"]["gateway"] = {"port": 8100}
        return {}
    async def daemon(current):
        return {"listen": "127.0.0.1:6767", "serverId": "srv_test"}
    stale = []
    async def poll(self):
        stale.append(self.actor.get("session"))
        raise RuntimeError("agent not found")
    monkeypatch.setattr("trajevo.interfaces.desk.Deployment.gateway", gateway)
    monkeypatch.setattr("trajevo.agents.host.daemon_status", daemon)
    monkeypatch.setattr("trajevo.interfaces.desk.Paseo.poll", poll)
    store, client = await prepare_desk(root, config)
    actor = store.data["actors"]["desk"]
    work = root / ".trajevo/desk/agent/work/desk"
    assert actor["mode"] == "default" and actor["server_id"] == "srv_test" and actor["workspace"] == str(work)
    assert (work / "CLAUDE.md").read_text(encoding="utf-8").startswith("# TrajEvo desk")
    home = root / ".trajevo/desk/agent/private/homes/desk"
    assert json.loads((home / ".claude/settings.json").read_text(encoding="utf-8")) == settings()
    assert not (work / ".claude/settings.json").exists()
    assert "trajevo" in json.loads((work / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert (work / ".claude/skills/trajevo-desk/SKILL.md").is_file()
    import os
    recorded = json.loads((root / ".trajevo/desk/operator-env.json").read_text(encoding="utf-8"))
    home = "USERPROFILE" if os.name == "nt" else "HOME"
    assert recorded[home] == os.environ[home] and not any("KEY" in name or "TOKEN" in name for name in recorded)
    env = json.loads((root / ".trajevo/desk/agent/private/desk-env.json").read_text(encoding="utf-8"))
    assert "/agent/desk" in env["ANTHROPIC_BASE_URL"] and "example-private-model-key" not in json.dumps(env)
    actor["session"] = "deleted-in-paseo"
    store.save()
    store, client = await prepare_desk(root, config)  # a session the operator deleted is replaced, not reused
    assert stale == ["deleted-in-paseo"] and "session" not in store.data["actors"]["desk"]
    assert store.data["actors"]["desk"]["previous_sessions"] == ["deleted-in-paseo"]
    assert desk_module.WELCOME


def test_the_link_opens_the_desk_workspace_or_the_paseo_home(tmp_path):
    from trajevo.interfaces.desk import session_link
    record = tmp_path / "paseo/agents/D-project-desk/agent-1.json"
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({"id": "agent-1", "workspaceId": "wks_1"}), encoding="utf-8")
    actor = {"url": "http://127.0.0.1:6767", "server_id": "srv_1", "session": "agent-1", "paseo_home": str(tmp_path / "paseo")}
    assert session_link(actor) == "http://127.0.0.1:6767/h/srv_1/workspace/wks_1"
    assert session_link({**actor, "session": "unknown"}) == "http://127.0.0.1:6767/"
