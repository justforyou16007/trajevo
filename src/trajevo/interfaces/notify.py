"""Tell the desk conversation that started a run what happened, from the run's own process.

Every run started from a desk records that conversation (`run.json` `desk.agent`). While the run's
`trajevo start` process holds the run it compares the run's state and appends what changed to
`runs/<run>/logs/events.jsonl`, each event addressed to that conversation; the journal is the only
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

from trajevo.agents.threads import observe
from trajevo.core.config import Config
from trajevo.core.fsutil import append_jsonl, read_json, read_jsonl, write_json, write_text
from trajevo.core.process import host_env, run
from trajevo.core.secrets import redact, run_secrets, scrub
from trajevo.core.state import Layout, Store

ENDED = ("completed", "incomplete", "budget_exhausted", "stopped", "interrupted")
GONE = ("archived", "deleted")
# A closed conversation wakes up when it is sent a message; one that errored takes the next one.
READY = ("idle", "closed", "error")
# How long a finished run waits for its conversation to take the last notice. The events stay in
# the run's journal either way, and the desk reads them with `events` when the operator returns.
FINISH_WAIT_S = 24 * 3600
PAUSE_S = 5
FINISH_PAUSE_MAX_S = 300  # after a run ends, between tries to tell a conversation that does not take messages


def journal(root: Path, agent: str | None = None) -> list[dict]:
    """The run's events, oldest first; with `agent`, only those addressed to that conversation."""
    return [event for event in read_jsonl(Layout(root).events)
            if isinstance(event.get("seq"), int) and (agent is None or event.get("agent") == agent)]


def acknowledged(root: Path, agent: str) -> int:
    """The last event of this run the conversation has read with `events`."""
    path = Layout(root).desk_state / "events-ack.json"
    return read_json(path).get(agent, 0) if path.exists() else 0


def acknowledge(root: Path, agent: str, seq: int) -> None:
    path = Layout(root).desk_state / "events-ack.json"
    with FileLock(str(Layout(root).lock("events-ack")), timeout=10):  # several desk conversations may read at once
        write_json(path, {**(read_json(path) if path.exists() else {}), agent: seq})


MILESTONE = 5  # accepted tasks between progress notices, when the desk samples what it gets


def snapshot(store: Store) -> dict:
    from trajevo.production.ledger import accepted
    progress: dict[str, int] = {}
    parents: dict[str, list[str]] = {}
    work = store.assignments()
    for (direction, name), (key, item) in accepted(store).items():
        kind = (work.get(item.get("assignment") or "") or {}).get("kind")
        if kind != "adopt" and not item.get("uncounted"):  # a seed is a parent here, not a task of this run
            progress[direction] = progress.get(direction, 0) + 1
        if kind in ("build", "adopt"):  # a parent a builder made, or a seed handed in again
            parents.setdefault(direction, []).append(name)
    actors = store.data["actors"]
    return {"status": store.data["status"], "progress": progress, "parents": {name: sorted(items) for name, items in parents.items()},
            "counts": {item["id"]: item["count"] for item in store.directions()}, "target": store.target(),
            "blocked": {name: (actors.get(name, {}).get("declared") or {}).get("note", "")
                        for name, item in store.assignments().items()
                        if item["status"] == "blocked" and not item.get("deciding") and not item.get("outage")},
            "outage": bool(store.data.get("outage")),
            "seeds_dropped": {name: f"{item.get('seed')}: {item.get('note', '')}" for name, item in work.items()
                              if item["kind"] == "adopt" and item["status"] == "unfinished"},
            "saturated": {name: item.get("reason", "") for name, item in (store.data.get("saturated") or {}).items()},
            "failed": {name: actor["failed"] for name, actor in actors.items() if actor.get("failed")},
            "paused": {name: item.get("reason", "") for name, item in (store.data.get("paused") or {}).items()},
            "unscored": sum(item.get("status") == "unscored" for item in store.submissions().values()),
            "reused": reused_progress(store)}


def reused_progress(store: Store) -> dict[str, dict]:
    """Each direction's reused library tasks and how they fared (`production/reuse.py`)."""
    from trajevo.production import reuse
    return {item["id"]: reuse.progress(store, item["id"]) for item in store.directions() if item.get("reuse")}


def why_ended(store: Store, status: str) -> str:
    """For a run that stopped on a failure, what failed, so the desk can decide from it."""
    if status not in ("incomplete", "interrupted"):
        return ""
    actors = store.data["actors"]
    causes = [f"direction {name} is paused: {item.get('reason', '')}" for name, item in (store.data.get("paused") or {}).items()]
    causes += [f"{name} is blocked: {(actors.get(name, {}).get('declared') or {}).get('note', '')}"
               for name, item in store.assignments().items() if item["status"] == "blocked" and not item.get("outage")]
    if store.data.get("outage"):
        causes.append("the model service was down: most sessions' model calls failed")
    causes += [f"{name}: {actor['failed']}" for name, actor in actors.items() if actor.get("failed")][-3:]
    log = store.layout.supervisor_log
    if not causes and log.exists():
        causes = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines() if "Error" in line][-2:]
    return (" Cause: " + " | ".join(causes)[:1500]) if causes else ""


def changes(store: Store, before: dict, after: dict) -> list[tuple[str, str]]:
    """Events worth the desk's attention between two snapshots of one run, as (kind, text)."""
    run_name, found = store.root.name, []
    ended_now = after["status"] != before.get("status") and after["status"] in ENDED
    if ended_now:
        summary = store.layout.export / "summary.json"
        data = read_json(summary) if summary.exists() else {}
        found.append(("run_ended", f"{run_name}: run ended with status {after['status']} ({data.get('accepted_tasks', 0)}/"
                                   f"{data.get('target_tasks') or '-'} accepted tasks, {data.get('n_trajectories', 0)} trajectories)."
                                   + why_ended(store, after["status"])))
    total_before, total_after = sum(before.get("progress", {}).values()), sum(after["progress"].values())
    if not ended_now and total_after // MILESTONE > total_before // MILESTONE:
        shares = ", ".join(f"{name} {count}/{after['counts'].get(name, 0)}" for name, count in sorted(after["progress"].items()))
        found.append(("progress", f"{run_name}: {total_after}/{after.get('target') or '-'} accepted tasks so far ({shares}). "
                                  "Read a few of the newest trajectories in export/ and judge whether they serve the request."))
    for name, count in after["progress"].items():
        wanted = after["counts"].get(name)
        if wanted and count >= wanted > before.get("progress", {}).get(name, 0):
            found.append(("direction_done", f"{run_name}: direction {name} has its share of {wanted} accepted tasks; it "
                                            "goes on while other directions fall short, up to its cap."))
    for name, reason in after.get("saturated", {}).items():
        if name not in before.get("saturated", {}) and "saturated" in before:
            found.append(("direction_saturated", f"{run_name}: direction {name} is saturated: {reason}. Its derive "
                                                 "assignments wait while a build assignment makes a new parent, and other "
                                                 "directions take its places. Read the failed reports: if its world is used "
                                                 f"up, say what to add (`trajevo tell {run_name} {name} \"...\"`); if it will "
                                                 "not give more, lower its count with `trajevo plan` or add a direction."))
    if after.get("outage") != before.get("outage", False) and "outage" in before:
        found.append(("model_outage", f"{run_name}: most sessions' model calls fail at once: the model service is down. "
                                      "Sessions that fail wait for it (one is tried every 10 minutes) and no new assignment "
                                      "starts; they are cancelled if it stays down for 4 hours. Nothing to decide unless "
                                      "the operator can fix the service." if after.get("outage")
                                      else f"{run_name}: the model service answers again; the waiting sessions go on."))
    for name, note in after["blocked"].items():
        if note != before.get("blocked", {}).get(name):
            found.append(("assignment_blocked", f"{run_name}: assignment {name} is blocked and asks: {note} "
                                                f"(answer with `trajevo tell {run_name} {name} \"...\"`)"))
    for name, tasks in after.get("parents", {}).items():
        new = [task for task in tasks if task not in before.get("parents", {}).get(name, [])]
        if new and "parents" in before:
            found.append(("parent_accepted", f"{run_name}: direction {name} has a new parent task ({', '.join(new)}); "
                                             f"{len(tasks)} parents so far, and derive assignments start from them. "
                                             "Read it and the direction's summary.md: derived tasks inherit both."))
    for name, note in after.get("seeds_dropped", {}).items():
        if name not in before.get("seeds_dropped", {}) and "seeds_dropped" in before:
            found.append(("seed_dropped", f"{run_name}: {name} could not bring its seed into this run ({note}). Retire "
                                          "the seed in the library if it is not worth another try, or raise the direction's "
                                          "`parents` with `trajevo plan` so a build assignment makes one instead."))
    for name, tried in after.get("reused", {}).items():
        earlier = before.get("reused", {}).get(name) or {}
        if "reused" in before and tried["named"] and not tried["waiting"] and (earlier.get("waiting") or earlier.get("named") != tried["named"]):
            why = f"; rejected for {tried['reasons']}" if tried["reasons"] else ""
            found.append(("reuse_judged", f"{run_name}: direction {name} has tried again all {tried['named']} library tasks it "
                                          f"reuses: {tried['accepted']} accepted, {tried['rejected']} rejected, "
                                          f"{tried['refused']} refused{why}. Read a few rejected reports: an item that no "
                                          "longer holds up can be retired (`trajevo library retire`); the places it leaves "
                                          "go to the direction's producers."))
    for name, reason in after.get("paused", {}).items():
        if name not in before.get("paused", {}):
            found.append(("direction_stuck", f"{run_name}: direction {name} gets no new assignments: {reason}. "
                                             f"Read their reports and notes, then guide it with `trajevo tell {run_name} {name} \"...\"` "
                                             "or change its brief with `trajevo plan`; either resumes it. Meanwhile other "
                                             "directions take its share; drop it (count 0) if it will not work."))
    if after["unscored"] >= before.get("unscored", 0) + 3:
        found.append(("unscored", f"{run_name}: {after['unscored']} submissions are unscored (a service failed). "
                                  "`trajevo status` shows why; the machine may be overloaded (`trajevo load`)."))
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
        self.saved = store.layout.desk_state / "snapshot.json"
        self.notified = store.layout.desk_state / "notified.json"
        self.actor: dict = {}  # delivery state (turn grace) for `observe`
        self.launched = os.environ.get("TRAJEVO_LAUNCHED_AT")  # set by `runs.launch`

    def scan(self) -> list[tuple[str, str]]:
        """Record what changed since the last scan, and the run report when one is due. Call only
        while holding the run. The first scan of a run is only its baseline."""
        current = snapshot(self.store)
        if not self.saved.exists():
            write_json(self.saved, current)
            return []
        new = changes(self.store, read_json(self.saved), current) + self.due_report(current)
        if new:
            seq = max((event["seq"] for event in journal(self.store.root)), default=0)
            append_jsonl(self.store.layout.events, [
                {"seq": seq + index + 1, "ts": time.time(), "run": self.store.root.name, "agent": self.agent, "kind": kind, "text": text}
                for index, (kind, text) in enumerate(new)])
        write_json(self.saved, current)
        return new

    def due_report(self, current: dict) -> list[tuple[str, str]]:
        """The run report, every `desk.review_minutes` while the run produces."""
        from trajevo.interfaces.digest import model_calls, report
        path = self.store.layout.desk_state / "report.json"
        state = read_json(path) if path.is_file() else None
        now = time.time()
        if state is None or current["status"] != "producing":
            write_json(path, {"at": now, "calls": model_calls(self.store)})
            return []
        if now - state["at"] < self.config.desk.review_minutes * 60:
            return []
        text = report(self.store, self.config, state["at"], state["calls"])
        write_json(path, {"at": now, "calls": model_calls(self.store)})
        return [("report", redact(self.store.root, text))]

    def unannounced(self) -> list[dict]:
        root = self.store.root
        seen = max(read_json(self.notified).get(self.agent, 0) if self.notified.exists() else 0, acknowledged(root, self.agent))
        return [event for event in journal(root, self.agent) if event["seq"] > seen]

    def secrets(self) -> set[str]:
        """Every credential the desk could be shown, removed from what it is sent."""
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
                    "Act on them (`trajevo events` lists every event not read yet) and tell the user what matters.\n")
            path = self.store.layout.outbox / f"desk-{self.agent}" / f"inbox/{events[-1]['seq']:05}.md"
            write_text(path, scrub(body, self.secrets()))
            await self.client.send(path)
            with FileLock(str(self.store.layout.lock("desk-notified")), timeout=10):  # an older process may still announce its own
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
        path = self.store.layout.launch
        if not (self.launched and path.exists() and read_json(path).get("launched_at") != self.launched):
            return False
        return (read_json(self.store.layout.run_json).get("desk") or {}).get("agent") == self.agent

    async def finish(self, interval: float = PAUSE_S) -> None:
        """After the run was freed: wait until every event is announced, the conversation is gone,
        or another process works on the run. Records nothing new; `scan` ran while holding the run."""
        deadline = time.monotonic() + FINISH_WAIT_S
        delay = interval
        while self.unannounced() and not self.superseded() and time.monotonic() < deadline:
            try:
                if await self.deliver() in GONE:
                    return  # nobody is left to tell
            except (RuntimeError, asyncio.TimeoutError, ValueError, KeyError, OSError, LockTimeout):
                pass
            if self.unannounced():
                await asyncio.sleep(delay)
                delay = min(delay * 2, FINISH_PAUSE_MAX_S)  # a closed conversation is asked less and less often
