"""The desk: one long-lived agent in the user's host Paseo that the operator talks to.

`trajevo` prepares its workspace (role, skill, MCP tools, permission rules), starts or reuses its
session, opens it in the browser, then watches runs and tells the desk about events while it is
idle. The desk acts only through `trajevo mcp`; paid tools ask the operator in Paseo.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
import webbrowser

from trajevo import runs
from filelock import FileLock, Timeout as LockTimeout

from trajevo.config import ConfigError, load_config
from trajevo.deployment import ASSETS, Deployment, outbox, stop
from trajevo.fsutil import read_json, write_inside, write_json
from trajevo.mcp import DESK, PAID, TOOLS
from trajevo.paseo import Paseo
from trajevo.state import Store
from trajevo.threads import Thread, deliver, observe

ENDED = ("completed", "incomplete", "budget_exhausted", "infrastructure_error", "stopped", "interrupted", "waiting_permission")
VERDICTS = ("accepted", "rejected", "infrastructure_error")
WELCOME = ("The operator just opened the TrajEvo desk. Greet them in their language in two or three "
           "sentences: what TrajEvo produces and that you start with their request. Then ask what they need.")


# Every built-in tool that reads, writes, runs or fetches anything; the desk uses its MCP tools and skill only.
DENIED = ("Bash", "TaskOutput", "TaskStop", "Read", "Glob", "Grep", "Write", "Edit", "NotebookEdit",
          "WebFetch", "WebSearch", "Task", "Agent")


def settings() -> dict:
    """The desk may use its tools and its skill; paid tools ask; nothing else is allowed, and the
    session can never be switched to a mode that skips the asking."""
    names = [f"mcp__trajevo__{tool['name']}" for tool in TOOLS]
    return {"enabledMcpjsonServers": ["trajevo"],
            "permissions": {"allow": [name for name in names if name.rsplit("__", 1)[1] not in PAID] + ["Skill"],
                            "ask": [name for name in names if name.rsplit("__", 1)[1] in PAID],
                            "deny": list(DENIED), "defaultMode": "default",
                            "disableBypassPermissionsMode": "disable"}}


# The desk session runs with its own private home; the runs its tools launch must use the operator's,
# where their Paseo daemon, Docker and tool configuration live. Paths only, no credentials.
OPERATOR_ENV = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PASEO_HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT")


def mcp_servers(project: Path, config_path: Path) -> dict:
    return {"mcpServers": {"trajevo": {"type": "stdio", "command": sys.executable,
                                       "args": ["-m", "trajevo.cli", "mcp", "--project", str(project), "--config", str(config_path)]}}}


def snapshot(store: Store) -> dict:
    data = store.data
    return {"status": data["status"],
            "tasks": {key: item.get("status") for key, item in data["submissions"].items()},
            "blocked": {name: (actor.get("declared") or {}).get("note", "") for name, actor in data["actors"].items()
                        if (actor.get("declared") or {}).get("status") == "blocked"}}


def changes(store: Store, before: dict, after: dict) -> list[tuple[str, str]]:
    """Events worth the desk's attention between two snapshots of one run, as (kind, text)."""
    from trajevo.pipeline import describe
    run, found = store.root.name, []
    if after["status"] != before.get("status"):
        if after["status"] == "prepared":
            titles = "; ".join(s.get("title", s["id"]) for s in store.data["scenes"])
            found.append(("analysis_finished", f"{run}: analysis finished with {len(store.data['scenes'])} scene(s): {titles}. "
                                               "Show scene_plan to the user and ask whether to start production and with how many trajectories."))
        elif after["status"] in ENDED:
            summary = store.root / "export/summary.json"
            qualifying = read_json(summary).get("n_trajectories", 0) if summary.exists() else 0
            found.append(("run_ended", f"{run}: run ended with status {after['status']} "
                                       f"({qualifying}/{store.data['target'] or '-'} qualifying trajectories)."))
    for key, status in after["tasks"].items():
        if status in VERDICTS and status != before.get("tasks", {}).get(key):
            item = store.data["submissions"][key]
            found.append(("task_" + status, f"{run}: {item.get('task') or key} {status}: {describe(item)}"))
    for agent, note in after["blocked"].items():
        if note != before.get("blocked", {}).get(agent):
            found.append(("author_question", f"{run}: author {agent} is blocked and asks: {note}"))
    return [(kind, runs.redact(store, text)) for kind, text in found]


class Watcher:
    """Turns run state changes into desk events. Sole writer of events.jsonl and snapshots.json."""
    def __init__(self, project: Path):
        self.project, self.root = project, project / DESK
        self.path, self.saved = self.root / "events.jsonl", self.root / "snapshots.json"

    def scan(self) -> list[dict]:
        first = not self.saved.exists()
        previous = read_json(self.saved) if not first else {}
        current, new = {}, []
        for store in runs.runs(self.project):
            identity = store.data["id"]
            current[identity] = snapshot(store)
            if not first:  # the first scan only records history; it is not news
                new.extend(changes(store, previous.get(identity, {}), current[identity]))
        seq = self.last_seq()
        events = [{"seq": seq + index + 1, "ts": time.time(), "kind": kind, "text": text} for index, (kind, text) in enumerate(new)]
        if events:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+b") as fh:
                fh.seek(0, 2)
                if fh.tell():
                    fh.seek(-1, 2)
                    if fh.read(1) != b"\n":
                        fh.write(b"\n")  # close a line torn by a crash
                fh.write("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events).encode("utf-8"))
        write_json(self.saved, current)
        return events

    def journal(self) -> list[dict]:
        events = []
        for line in self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a line torn by a crash
            if isinstance(event, dict) and isinstance(event.get("seq"), int):
                events.append(event)
        return events

    def last_seq(self) -> int:
        events = self.journal()
        return events[-1]["seq"] if events else 0


def desk_store(project: Path, config) -> Store:
    root = project / DESK / "agent"
    store = Store(root) if (root / "run.json").exists() else Store.create(root, config, "TrajEvo desk", None)
    # The desk follows the current configuration; runs keep their own.
    store.data.update(config=config.public(), config_sha256=config.fingerprint(), cwd=str(project), status="desk")
    store.save()
    return store


async def prepare_desk(project: Path, config_path: Path) -> tuple[Store, Paseo]:
    from trajevo.host import host_session
    config = load_config(config_path)
    store = desk_store(project, config)
    # Read by `trajevo mcp` on every launch: a running tool server picks up a changed environment too.
    write_json(project / DESK / "operator-env.json", {name: os.environ[name] for name in OPERATOR_ENV if os.environ.get(name)})
    deployment = Deployment(store, config)
    await deployment.gateway()
    actor = await host_session(deployment, "desk", "desk", ("trajevo-desk",), "desk")
    actor.update(mode="default", title="TrajEvo 总控")
    store.save()
    work = Path(actor["workspace"])
    role = (ASSETS / "desk.md").read_text(encoding="utf-8")
    for name in ("CLAUDE.md", "AGENTS.md"):
        write_inside(work, name, role)
    write_inside(work, ".mcp.json", json.dumps(mcp_servers(project, config_path), indent=2))
    # User scope of the desk's own Claude home: Claude Code ignores a project's allow rules until
    # the workspace is trusted, and this file is outside anything the desk could touch.
    write_json(Path(actor["home"]) / ".claude/settings.json", settings())
    client = Paseo(store, config, "desk")
    if actor.get("session"):
        try:
            await client.poll()
        except RuntimeError:  # the operator deleted the session in Paseo: start a new one
            actor.setdefault("previous_sessions", []).append(actor.pop("session"))
            store.save()
    return store, client


def session_link(actor: dict) -> str:
    """The Paseo page of the desk conversation. Paseo addresses it by workspace, which only the
    daemon's own agent record names; without it the operator lands on the Paseo home page."""
    base = actor["url"].rstrip("/")
    home, session = actor.get("paseo_home"), actor.get("session")
    for record in Path(home).glob(f"agents/*/{session}.json") if home and session else []:
        try:
            workspace = json.loads(record.read_text(encoding="utf-8")).get("workspaceId")
        except (OSError, ValueError):
            continue
        if workspace and actor.get("server_id"):
            return f"{base}/h/{actor['server_id']}/workspace/{workspace}"
    return base + "/"


async def deliver_events(store: Store, client: Paseo, watcher: Watcher) -> None:
    """Once the desk is idle, tell it about journal events it has neither been told about nor fetched
    with `events` meanwhile. Notification state comes from the journal, so events written just
    before a crash are still announced."""
    actor = store.data["actors"]["desk"]
    if observe(actor, await client.poll()) != "idle":
        return
    ack = watcher.root / "events-ack.json"
    seen = max(actor.get("notified_seq", 0), read_json(ack).get("seq", 0) if ack.exists() else 0)
    events = [event for event in watcher.journal() if event["seq"] > seen]
    thread = Thread(store.root, "desk")
    if events:
        lines = "\n".join(f"- {event['text']}" for event in events[:10])
        more = f"\n- (+{len(events) - 10} more)" if len(events) > 10 else ""
        thread.queue("report", f"{len(events)} new TrajEvo event(s):\n{lines}{more}\n\nCall the `events` tool for the full list, "
                     "then tell the user what matters and what you suggest next.", 1)
        actor["notified_seq"] = events[-1]["seq"]
        store.save()
    if thread.pending():
        await deliver(thread, client, actor, outbox(store, "desk"))
        store.save()


async def run_desk(project: Path, config_path: Path, open_browser: bool = True) -> None:
    project, config_path = project.resolve(), (project / config_path).resolve()
    (project / DESK).mkdir(parents=True, exist_ok=True)
    try:
        owner = FileLock(str(project / DESK / "desk.lock"), timeout=0)
        owner.acquire()
    except LockTimeout:
        raise ConfigError("the desk is already open in another `trajevo` process") from None
    try:
        store, client = await prepare_desk(project, config_path)
        try:
            await client.start(WELCOME)
            link = session_link(store.data["actors"]["desk"])
            print(f"TrajEvo desk: {link}  (the conversation is titled \"TrajEvo 总控\")\nProject: {project}\n"
                  "Press Ctrl+C to close the desk; runs keep going and `trajevo` reopens the same conversation.", flush=True)
            if open_browser:
                await asyncio.to_thread(webbrowser.open, link)
            watcher = Watcher(project)
            poll = max(store.data["config"]["paseo"].get("poll_s", 3), 3)
            while True:
                watcher.scan()
                await deliver_events(store, client, watcher)
                await asyncio.sleep(poll)
        finally:
            await stop(store)  # the desk's gateway; the session stays in Paseo for next time
    finally:
        owner.release()
