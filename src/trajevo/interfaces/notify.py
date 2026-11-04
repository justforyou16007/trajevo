"""Tell the desk conversation that started a run what happened, from the run's own process.

Every run started from a desk records that conversation (`run.json` `desk.agent`). While the run's
`trajevo start` process holds the run it compares the run's state and appends what changed to
`runs/<run>/events.jsonl`, each event addressed to that conversation; the journal is the only
record. Whenever the conversation can take a message the process sends it the events it has not
announced yet (and the desk has not already read with `events`). A notice whose sending failed or
was cut off is sent again: a repeated notice costs one short desk turn, a lost one could leave an
author's question unanswered. When the run ends, the process records the last change while it still
holds the run, frees the run for the next step, then waits until the last notice is out.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time

from filelock import FileLock, Timeout as LockTimeout

from trajevo.agents.deployment import outbox
from trajevo.agents.threads import observe
from trajevo.core.config import Config
from trajevo.core.fsutil import append_jsonl, read_json, read_jsonl, write_json, write_text
from trajevo.core.process import host_env, run
from trajevo.core.secrets import redact, run_secrets, scrub
from trajevo.core.state import Store

ENDED = ("completed", "incomplete", "budget_exhausted", "infrastructure_error", "stopped", "interrupted", "waiting_permission")
VERDICTS = ("accepted", "rejected", "infrastructure_error")
GONE = ("archived", "deleted")
# A closed conversation wakes up when it is sent a message; one that errored takes the next one.
READY = ("idle", "closed", "error")
# How long a finished run waits for its conversation to take the last notice. The events stay in
# the run's journal either way, and the desk reads them with `events` when the operator returns.
FINISH_WAIT_S = 24 * 3600
PAUSE_S = 5


def journal(root: Path, agent: str | None = None) -> list[dict]:
    """The run's events, oldest first; with `agent`, only those addressed to that conversation."""
    return [event for event in read_jsonl(root / "events.jsonl")
            if isinstance(event.get("seq"), int) and (agent is None or event.get("agent") == agent)]


def acknowledged(root: Path, agent: str) -> int:
    """The last event of this run the conversation has read with `events`."""
    path = root / "private/events-ack.json"
    return read_json(path).get(agent, 0) if path.exists() else 0


def acknowledge(root: Path, agent: str, seq: int) -> None:
    path = root / "private/events-ack.json"
    path.parent.mkdir(exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=10):  # several desk conversations may read at once
        write_json(path, {**(read_json(path) if path.exists() else {}), agent: seq})


def snapshot(store: Store) -> dict:
    data = store.data
    return {"status": data["status"],
            "tasks": {key: item.get("status") for key, item in data["submissions"].items()},
            "blocked": {name: (actor.get("declared") or {}).get("note", "") for name, actor in data["actors"].items()
                        if (actor.get("declared") or {}).get("status") == "blocked"}}


def changes(store: Store, before: dict, after: dict) -> list[tuple[str, str]]:
    """Events worth the desk's attention between two snapshots of one run, as (kind, text)."""
    from trajevo.production.pipeline import describe
    run_name, found = store.root.name, []
    if after["status"] != before.get("status"):
        if after["status"] == "prepared":
            titles = "; ".join(s.get("title", s["id"]) for s in store.data["scenes"])
            found.append(("analysis_finished", f"{run_name}: analysis finished with {len(store.data['scenes'])} scene(s): {titles}. "
                                               "Show scene_plan to the user and ask whether to start production and with how many trajectories."))
        elif after["status"] in ENDED:
            summary = store.root / "export/summary.json"
            qualifying = read_json(summary).get("n_trajectories", 0) if summary.exists() else 0
            found.append(("run_ended", f"{run_name}: run ended with status {after['status']} "
                                       f"({qualifying}/{store.data['target'] or '-'} qualifying trajectories)."))
    for key, status in after["tasks"].items():
        if status in VERDICTS and status != before.get("tasks", {}).get(key):
            item = store.data["submissions"][key]
            found.append(("task_" + status, f"{run_name}: {item.get('task') or key} {status}: {describe(item)}"))
    for agent, note in after["blocked"].items():
        if note != before.get("blocked", {}).get(agent):
            found.append(("author_question", f"{run_name}: author {agent} is blocked and asks: {note}"))
    return [(kind, redact(store.root, text)) for kind, text in found]


class DeskClient:
    """The desk conversation, reached through the host Paseo CLI."""
    def __init__(self, config: Config, agent_id: str):
        from trajevo.agents.host import command
        self.argv, self.agent_id = command(config.paseo.command), agent_id
        self.selector = ["--home", config.paseo.home] if config.paseo.home else []

    async def _paseo(self, *args: str) -> str:
        return await run([*self.argv, *args], env=host_env(), separate_stderr=True, timeout=60)

    async def poll(self) -> dict:
        try:
            item = json.loads(await self._paseo("inspect", *self.selector, "--json", self.agent_id))
        except RuntimeError as exc:
            if "AGENT_NOT_FOUND" in str(exc):
                return {"status": "deleted", "pending_permissions": [], "last_error": None}
            raise
        status = "archived" if item.get("Archived") else item["Status"]
        return {"status": status, "pending_permissions": item.get("PendingPermissions", []), "last_error": item.get("LastError")}

    async def send(self, path: Path) -> None:
        await self._paseo("send", *self.selector, "--no-wait", self.agent_id, "--prompt-file", str(path))


class Notifier:
    def __init__(self, store: Store, config: Config, client: DeskClient | None = None):
        self.store, self.config, self.agent = store, config, store.data["desk"]["agent"]
        self.client = client or DeskClient(config, self.agent)
        self.saved = store.root / "private/desk-snapshot.json"
        self.notified = store.root / "private/desk-notified.json"
        self.actor: dict = {}  # delivery state (turn grace) for `observe`
        self.launched = os.environ.get("TRAJEVO_LAUNCHED_AT")  # set by `runs.launch`

    def scan(self) -> list[tuple[str, str]]:
        """Record what changed since the last scan. Call only while holding the run. The first scan
        of a run is only its baseline."""
        current = snapshot(self.store)
        if not self.saved.exists():
            write_json(self.saved, current)
            return []
        new = changes(self.store, read_json(self.saved), current)
        if new:
            seq = max((event["seq"] for event in journal(self.store.root)), default=0)
            append_jsonl(self.store.root / "events.jsonl", [
                {"seq": seq + index + 1, "ts": time.time(), "run": self.store.root.name, "agent": self.agent, "kind": kind, "text": text}
                for index, (kind, text) in enumerate(new)])
        write_json(self.saved, current)
        return new

    def unannounced(self) -> list[dict]:
        root = self.store.root
        seen = max(read_json(self.notified).get(self.agent, 0) if self.notified.exists() else 0, acknowledged(root, self.agent))
        return [event for event in journal(root, self.agent) if event["seq"] > seen]

    def secrets(self) -> set[str]:
        """Every credential the desk could be shown, as `trajevo mcp` removes them from its output."""
        found = run_secrets(self.config.desk.path() / ".trajevo/state")
        for path in self.store.root.parent.glob("*/run.json"):
            found |= run_secrets(path.parent)
        return found

    async def deliver(self) -> str:
        """Send the unannounced events if the conversation can take a message; returns its status."""
        state = await self.client.poll()
        if state["status"] in GONE:
            return state["status"]
        status = observe(self.actor, state)
        events = self.unannounced()
        if events and status in READY and not state["pending_permissions"]:
            lines = "\n".join(f"- {event['text']}" for event in events)
            body = (f"# TrajEvo: {len(events)} new event(s) for run `{self.store.root.name}`\n\n{lines}\n\n"
                    "Call the `events` tool for details, then tell the user what matters and what you suggest next.\n")
            path = outbox(self.store, f"desk-{self.agent}") / f"inbox/{events[-1]['seq']:05}.md"
            write_text(path, scrub(body, self.secrets()))
            await self.client.send(path)
            with FileLock(str(self.notified) + ".lock", timeout=10):  # an older process may still announce its own
                write_json(self.notified, {**(read_json(self.notified) if self.notified.exists() else {}), self.agent: events[-1]["seq"]})
            self.actor["turn"] = {"sent_at": time.time(), "seen_running": False}
        return status

    async def watch(self, interval: float = PAUSE_S) -> None:
        while True:
            try:
                self.scan()
                await self.deliver()
            except (RuntimeError, asyncio.TimeoutError, ValueError, KeyError, OSError, LockTimeout) as exc:
                # Paseo or the disk is briefly unavailable; the next round records and announces it.
                print(f"desk notice: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
            await asyncio.sleep(interval)

    def superseded(self) -> bool:
        """Whether a later `trajevo start` for the same conversation took the run over; it announces
        what is left. One started from another conversation announces only its own events."""
        path = self.store.root / "private/launch.json"
        if not (self.launched and path.exists() and read_json(path).get("launched_at") != self.launched):
            return False
        return (read_json(self.store.root / "run.json").get("desk") or {}).get("agent") == self.agent

    async def finish(self, interval: float = PAUSE_S) -> None:
        """After the run was freed: wait until every event is announced, the conversation is gone,
        or another process works on the run. Records nothing new; `scan` ran while holding the run."""
        deadline = time.monotonic() + FINISH_WAIT_S
        while self.unannounced() and not self.superseded() and time.monotonic() < deadline:
            try:
                if await self.deliver() in GONE:
                    return  # nobody is left to tell
            except (RuntimeError, asyncio.TimeoutError, ValueError, KeyError, OSError, LockTimeout):
                pass
            if self.unannounced():
                await asyncio.sleep(interval)
