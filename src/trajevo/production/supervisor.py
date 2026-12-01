"""The run's supervisor (`trajevo start` launches it in the background): it hands out assignments
while directions want accepted tasks, within the number of sessions the desk allows (`trajevo
load`). Each assignment is a fresh producer session (`agents/local.py`, Claude Code or Codex run
as CLI processes) that makes one task: a build assignment builds its direction's world and a parent
task, a derive assignment works offline on a copy of an accepted task. The supervisor starts it,
passes it the desk's messages, checks in on it when it is idle, resumes a turn a failure cut short,
warns it at its deadline and ends it when its task is accepted or its time is up. It does not
evaluate anything: producers do that with `trajevo submit`."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import sys
import time

from trajevo.agents.deployment import ADOPT_SKILLS, ASSETS, BUILD_SKILLS, DERIVE_SKILLS, SALVAGE_SKILLS, Deployment
from trajevo.agents.host import host_session
from trajevo.agents.local import LocalSession
from trajevo.agents.threads import Thread, deliver, log_name, observe, resume_after_error, resume_after_failure
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import last_jsonl, read_json, remove_tree, write_inside, write_json, write_text
from trajevo.core.secrets import redact
from trajevo.core.state import Store
from trajevo.data.export import export_inputs, export_run, usage_report
from trajevo.production import assignments as planner
from trajevo.production.submit import evaluating

IDLE = {"status": "idle"}


@dataclass(frozen=True)
class Round:
    """What one round of `tend` reads once and every assignment's checks share."""
    now: float
    accepted: set[str]
    open_ids: set[str]
    live: set[str]
    states: dict[str, dict | BaseException]
    subs: dict[str, dict]
# What each kind of assignment's session gets: its skills and its role (CLAUDE.md / AGENTS.md).
SESSIONS = {"build": (BUILD_SKILLS, "builder"), "derive": (DERIVE_SKILLS, "deriver"),
            "adopt": (ADOPT_SKILLS, "adopter"), "salvage": (SALVAGE_SKILLS, "salvager")}
# Rounds in a row a session may fail to answer (a busy machine) before its assignment is ended.
SLOW_ROUNDS = 10
EXPORT_EVERY_S = 120
# When most sessions' model calls fail at once, the model service is down, not the sessions: they
# wait instead of being cancelled, one is tried again this often, and they are cancelled after all
# when the service has not answered for OUTAGE_GIVE_UP_S.
OUTAGE_PROBE_S = 600
OUTAGE_GIVE_UP_S = 4 * 3600
EXPORT_REFRESH_S = 1800  # an export of unchanged inputs is written again this often all the same
BRIEF = ("Your role is in CLAUDE.md / AGENTS.md in this workspace and your assignment in assignment.md. "
         "Read them, then make the task the assignment asks for, check it and submit it.")


class Supervisor:
    def __init__(self, store: Store, config: Config, command: str, env: dict[str, str]):
        self.store, self.config, self.command, self.env = store, config, command, env
        self.deployment = Deployment(store, config)
        self.clients: dict[str, LocalSession] = {}
        self.exported_at = 0.0
        self.export_made: tuple[str, float] = ("", 0.0)  # the inputs of the last export written, and when
        self.counted: tuple[tuple | None, dict[str, int], set[str]] = (None, {}, set())

    def redact(self, text: str) -> str:
        return redact(self.store.root, text, self.config)

    @property
    def assignments(self) -> dict[str, dict]:
        return self.store.data.setdefault("assignments", {})

    def accepted(self) -> tuple[dict[str, int], set[str]]:
        """Tasks this run made per direction (seeds handed in again are not counted) and the
        assignments whose work is done: a task accepted and counted, or a seed handed in again (a
        task the model's pass rate leaves uncounted keeps its assignment at work); counted again when the ledger
        grows."""
        path = self.store.layout.ledger
        stamp = (path.stat().st_size, path.stat().st_mtime_ns) if path.is_file() else None
        if self.counted[0] != stamp or stamp is None:
            members = planner.pool(self.store)
            self.counted = (stamp, {name: len(planner.made(self.store, items)) for name, items in members.items()},
                            {item["assignment"] for items in members.values() for _, item in items
                             if item.get("assignment") and not item.get("uncounted")})
        return self.counted[1], self.counted[2]

    def progress(self) -> dict[str, int]:
        return self.accepted()[0]

    def open_directions(self) -> list[dict]:
        """The directions that may still take tasks: none once the run has its target, otherwise
        those below their cap."""
        progress = self.progress()
        if sum(progress.values()) >= self.store.target():
            return []
        return [item for item in self.store.directions()
                if item["count"] and progress.get(item["id"], 0) < planner.cap(item, self.config)]

    def declared(self, assignment: str) -> dict | None:
        path = self.store.assignment_dir(assignment) / ".trajevo/status.json"
        try:
            data = read_json(path) if path.is_file() else None
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("status") in ("done", "blocked") else None

    def tell(self, assignment: str, kind: str, body: str) -> None:
        Thread(self.store.root, self.actor_id_of(assignment)).queue(kind, body, 1)

    # Starting and ending assignments

    def actor_id_of(self, name: str) -> str:
        """The live session/actor owning `name` (its own id, or the host session it reused)."""
        return self.assignments.get(name, {}).get("session_host") or name

    def last_context_tokens(self, actor_id: str) -> int | None:
        """Last observed prompt token size of `actor_id`'s producer session, for deciding whether
        its context is still light enough to take a follow-up task on the same environment."""
        record = last_jsonl(
            self.store.layout.session_calls / f"{log_name(actor_id)}.jsonl",
            lambda row: row.get("status") == 200 and row.get("path") == "v1/messages",
        )
        if not record:
            return None
        usage = (record.get("response") or {}).get("usage")
        if not isinstance(usage, dict):
            return None
        if not record.get("usage_normalized"):
            from trajevo.data.records import normalize_anthropic_usage
            usage, _ = normalize_anthropic_usage(usage)
        return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))

    def can_continue_session(self, name: str, item: dict, rnd: Round) -> dict | None:
        """When a live Claude Code derive session finishes its task with room left in
        `assignments.tasks_per_session` and context under `session_reuse_max_tokens`, plan one
        follow-up derive assignment on the exact same frozen environment so the warm session
        skips cold start and reuses its prefix cache."""
        settings = self.config.assignments
        if settings.tasks_per_session <= 1 or item.get("kind") != "derive" or item.get("track") != "harness":
            return None
        if self.config.role("producer").harness != "claude-code" or self.store.data.get("outage"):
            return None
        if item["direction"] not in rnd.open_ids:
            return None
        host_id = self.actor_id_of(name)
        client = self.clients.get(host_id)
        if client is None or not client.live or not client.alive():
            return None
        actor = self.store.data["actors"].get(host_id) or {}
        if actor.get("tasks_done", 0) + 1 >= settings.tasks_per_session:
            return None
        ctx = self.last_context_tokens(host_id)
        if ctx is not None and ctx > settings.session_reuse_max_tokens:
            return None
        env_digest = (rnd.subs.get(item.get("parent") or "") or {}).get("environment")
        if not env_digest:
            return None
        # Check target and direction room without exceeding either.
        members = planner.pool(self.store)
        live_all = [a for k, a in self.assignments.items() if k != name and a["status"] in planner.LIVE and a["kind"] != "adopt"]
        from trajevo.production.reuse import pending
        waiting = {d["id"]: pending(self.store, d["id"]) for d in self.store.directions()}
        left = self.store.target() - sum(len(planner.made(self.store, items)) for items in members.values()) - len(live_all) - sum(waiting.values())
        direction = self.store.direction(item["direction"])
        mine = members.get(item["direction"], [])
        own = planner.made(self.store, mine)
        live_dir = [a for a in live_all if a["direction"] == item["direction"]]
        room = planner.cap(direction, self.config) - len(own) - len(live_dir) - waiting[item["direction"]]
        if left <= 0 or room <= 0 or planner.paused(self.store, self.config, item["direction"]):
            return None
        if planner.saturated(self.store, self.config, item["direction"], mine, rnd.subs):
            return None
        existing = self.assignments
        dropped = set(self.store.data.get("dropped_parents", []))
        fam_limit = settings.max_family_descendants
        fam_counts = planner.family_descendants(self.store, mine, existing, rnd.subs)
        same_env = []
        for key, sub in mine:
            if (sub.get("environment") or "")[:16] != env_digest[:16] or key in dropped:
                continue
            root, depth = planner.lineage(self.store, key, existing, rnd.subs)
            if depth >= settings.max_depth:
                continue
            if fam_limit is not None and fam_counts[root] >= fam_limit:
                continue
            same_env.append((key, sub))
        if not same_env:
            return None
        follow = planner.new_assignment(self.store, self.config, item["direction"], "derive", same_env, [], rnd.now, subs=rnd.subs)
        follow["session_host"] = host_id
        return follow

    async def handoff_to_next(self, prev_name: str, follow: dict) -> None:
        """Settle `prev_name` as accepted while keeping its live Claude Code process running to work
        on `follow` (same direction, same frozen environment)."""
        host_id = self.actor_id_of(prev_name)
        prev = self.assignments[prev_name]
        prev["status"] = "accepted"
        prev["ended_at"] = time.time()
        prev.pop("deciding", None)
        print(f"Assignment {prev_name} ended accepted (reusing live session {host_id} for {follow['id']})", flush=True)

        name = follow["id"]
        self.assignments[name] = follow
        work = planner.prepare(self.store, follow)
        follow["started_at"] = time.time()
        follow["deadline"] = follow["started_at"] + follow["minutes"] * 60
        follow["status"] = "running"
        write_text(work / "assignment.md", planner.render(self.store, self.config, follow, self.command))
        # Point the running session's CLI commands (`submit`, `check`, `claim`, `note`, `done`, `blocked`)
        # at the new assignment id via `.trajevo/current.json` in the host workspace.
        write_json(self.store.assignment_dir(host_id) / ".trajevo/current.json", {"assignment": name, "at": time.time()})
        actor = self.store.data["actors"][host_id]
        actor["assignment"] = name
        actor["tasks_done"] = actor.get("tasks_done", 0) + 1
        actor.pop("nudges", None)
        actor.pop("model_errors", None)
        self.store.save()
        copy = planner.copy_name(follow)
        self.tell(
            host_id, "user",
            f"Your previous task (`{prev_name}`) was ACCEPTED! Because your session already knows this frozen "
            f"environment well, you are taking one follow-up derive assignment `{name}` on the SAME environment "
            f"(your `trajevo` commands now automatically target `{name}`).\n\n"
            f"- New workspace: `{work}`\n"
            f"- New assignment page: `{work / 'assignment.md'}` (read it once)\n"
            f"- New task directory: `{work / 'tasks' / copy}` (edit this directory and pass its full path to `trajevo check` and `trajevo submit`)\n\n"
            f"Make a distinct task (different workflow/rule/tool branch from `{prev_name}`), check it, and submit it.",
        )
        await self.deliver_now(host_id)
        print(f"Assignment {name} (derive, from {follow['parent_task']}, reused session {host_id}): {work}", flush=True)

    async def launch(self, item: dict) -> None:
        name = item["id"]
        self.assignments[name] = item
        work = planner.prepare(self.store, item)
        item["started_at"] = time.time()
        item["deadline"] = item["started_at"] + item["minutes"] * 60
        env = {**self.env, "TRAJEVO_RUN": self.store.root.name, "TRAJEVO_DIRECTION": item["direction"], "TRAJEVO_ASSIGNMENT": name}
        skills, role_name = SESSIONS[item["kind"]]
        actor = await host_session(self.deployment, name, "producer", skills, log_name(name),
                                   work, f"{self.store.root.name} · {name}", env)
        actor.update(assignment=name, offline=item["kind"] != "build")  # only a build session gets network tools
        role = (ASSETS / f"roles/{role_name}.md").read_text(encoding="utf-8")
        for file in ("CLAUDE.md", "AGENTS.md"):
            write_inside(work, file, role)
        write_text(work / "assignment.md", planner.render(self.store, self.config, item, self.command))
        self.clients[name] = LocalSession(self.store, self.config, name)
        if not Thread(self.store.root, name).has("brief", 1):
            self.tell(name, "brief", BRIEF)
        item["status"] = "running"
        self.store.save()
        origin = (f", rescue {item['salvage_from']}" if item.get("salvage_from")
                  else f", from {item['parent_task']}" if item.get("parent")
                  else f", seed {item['seed']}" if item.get("seed") else "")
        print(f"Assignment {name} ({item['kind']}{origin}): {actor['workspace']}", flush=True)

    async def retire(self, name: str) -> bool:
        """Stop an assignment's session; whether it stopped."""
        host_id = self.actor_id_of(name)
        if host_id not in self.clients and host_id not in self.store.data["actors"]:
            return True  # its session was never made
        client = self.clients.pop(host_id, None) or LocalSession(self.store, self.config, host_id)
        try:
            await client.stop()
            return True
        except Exception as exc:
            self.clients[host_id] = client
            print(f"Could not stop the session of {name} ({exc}); trying again.", file=sys.stderr)
            return False

    async def end(self, name: str, status: str, note: str = "") -> None:
        """Stop an assignment's session and settle it. One whose session would not stop keeps its
        place (and a build assignment its direction's world) until a later round stops it."""
        if await self.retire(name):
            self.assignments[name].pop("ending", None)
            self.settle(name, status, note)
        else:
            self.assignments[name]["ending"] = {"status": status, "note": note}

    def evaluating(self) -> set[str]:
        """Assignments with a submission a live process is evaluating (or still preparing)."""
        found = set()
        for key in evaluating(self.store):
            handed = self.store.layout.evaluations / key / "handed.json"
            item = self.store.submission(key) or (read_json(handed) if handed.is_file() else {})
            if item.get("assignment"):
                found.add(item["assignment"])
        return found

    def settle(self, name: str, status: str, note: str = "") -> None:
        """End an assignment. One whose submission is still being evaluated waits for its verdict."""
        item = self.assignments[name]
        if status == "unfinished" and name in self.evaluating():
            status = "evaluating"
        item["status"] = status
        if note:
            item["note"] = note[:300]
        if status in planner.ENDED:
            item["ended_at"] = time.time()
            item.pop("deciding", None)  # an ended assignment waits for no decision
            print(f"Assignment {name} ended {status}" + (f": {note[:200]}" if note else ""), flush=True)
            # Its session's home (CLI settings, the CLI's own copy of the conversation) only served
            # to resume it; the session's events stay in logs/sessions/.
            remove_tree(self.store.layout.homes / self.actor_id_of(name))

    async def hold(self, name: str, now: float) -> None:
        """An assignment that used its revisions waits for the desk, its place and its session's
        process freed (the session resumes if it goes on): the desk tells it to go on, with one
        revision more, or ends it. The run report lists it with the default it gets otherwise."""
        item = self.assignments[name]
        near = planner.near_miss(self.store, name)
        await self.retire(name)
        item.update(status="blocked", blocked_at=now,
                    deciding={"since": now, "near_miss": near, "default": "one more revision" if near else "end"})
        print(f"{name} used its revisions; the desk decides ({near or 'not a near miss'}).", flush=True)

    def decision(self, name: str) -> dict | None:
        path = planner.decision_path(self.store, name)
        try:
            return read_json(path) if path.is_file() else None
        except (OSError, ValueError):
            return None

    async def end_by_desk(self, name: str, decision: dict) -> None:
        """The desk ended an assignment (`trajevo end`), and maybe derivation from its parent."""
        item = self.assignments[name]
        if decision.get("drop_parent") and item.get("parent"):
            dropped = self.store.data.setdefault("dropped_parents", [])
            if item["parent"] not in dropped:
                dropped.append(item["parent"])
        reason = decision.get("reason") or "the desk ended it"
        await self.finish(name, "done", f"The desk ended this assignment: {reason}. Stop now; the session ends.",
                          "unfinished", f"ended by the desk: {reason}")
        planner.decision_path(self.store, name).unlink(missing_ok=True)

    async def finish(self, name: str, kind: str, body: str, status: str, note: str = "") -> None:
        """Tell the session why it ends, then end it."""
        self.tell(name, kind, body)
        await self.deliver_now(name)
        await self.end(name, status, note)

    # The supervisor's rounds

    async def fill(self) -> int:
        """Settle assignments waiting for a verdict, record paused directions, and start new
        assignments for the free places. Returns how many it started."""
        _, accepted = self.accepted()
        live = self.evaluating()
        for name, item in self.assignments.items():
            if item["status"] == "evaluating" and name not in live:
                if name in accepted:
                    self.settle(name, "accepted")
                else:
                    self.settle(name, "unfinished", item.get("note") or "its submission was not accepted")
        paused = self.store.data.setdefault("paused", {})
        saturated = self.store.data.setdefault("saturated", {})
        members, subs = planner.pool(self.store), self.store.submissions()  # read once for every direction
        for direction in self.store.directions():
            for record, reason in ((paused, planner.paused(self.store, self.config, direction["id"])),
                                   (saturated, planner.saturated(self.store, self.config, direction["id"],
                                                                 members.get(direction["id"], []), subs))):
                if reason and direction["id"] not in record:
                    record[direction["id"]] = {"since": time.time(), "reason": reason}
                elif not reason:
                    record.pop(direction["id"], None)
        started = 0
        # An assignment the desk answered resumes at the next free place: those places are not
        # handed to new assignments, or answered ones could wait behind new work for hours.
        answered = sum(item["status"] == "blocked" and bool(Thread(self.store.root, self.actor_id_of(name)).pending())
                       for name, item in self.assignments.items())
        free = self.store.load(self.config)["producers"] - planner.working(self.store) - answered
        if self.store.data.get("outage"):
            free = 0  # a new session would only fail too; those waiting go on first when it is over
        for item in planner.plan_next(self.store, self.config, members=members, free=free):
            try:
                await self.launch(item)
                await self.deliver_now(item["id"])  # it starts working now, not after every launch of the round
            except (ConfigError, RuntimeError, OSError, asyncio.TimeoutError) as exc:
                # The machine failed, not the producer: the place is offered again next round.
                print(f"Assignment {item['id']} could not start ({type(exc).__name__}: {exc}).", file=sys.stderr)
                await self.end(item["id"], "cancelled", f"it could not start: {exc}")
                self.store.save()
                break  # the rest of the round waits for the next one
            started += 1
        started += await self.reuse()
        self.store.save()
        return started

    async def reuse(self) -> int:
        """Hand in the directions' library tasks still to be tried again (`reuse` in the plan) and
        evaluate again those whose evaluation ended without a verdict, each in an evaluator of its
        own, as many at once as there are trial places. Returns how many it started."""
        from pathlib import Path
        from trajevo.production import reuse
        from trajevo.production.submit import spawn
        for line in reuse.merge(self.store):
            print(line, flush=True)
        fresh, again, busy = reuse.due(self.store)
        room = self.store.load(self.config)["trials"] - busy
        if room <= 0 or not (fresh or again):
            return 0
        config_path, project = Path(self.env["TRAJEVO_CONFIG"]), Path(self.env["TRAJEVO_PROJECT"])
        started = 0
        for key in again[:max(0, room)]:
            reuse.unscored(self.store, key)
            spawn(self.store, key, config_path, project)
            started += 1
        for direction, ident in fresh[:max(0, room - started)]:
            try:
                reuse.start(self.store, direction, ident, config_path, project)
            except ConfigError as exc:  # the library item no longer loads here; it is not tried again
                print(f"Reused {ident} was refused: {exc}", file=sys.stderr)
                continue
            except (RuntimeError, OSError) as exc:  # the machine failed: next round
                print(f"Reused {ident} could not be handed in ({type(exc).__name__}: {exc}).", file=sys.stderr)
                break
            started += 1
        return started

    async def deliver_now(self, name: str) -> None:
        host_id = self.actor_id_of(name)
        actor, client = self.store.data["actors"].get(host_id), self.clients.get(host_id)
        if actor is None or client is None:
            return
        try:
            await deliver(Thread(self.store.root, host_id), client, actor, self.store.layout.outbox / host_id, redact=self.redact)
        except (RuntimeError, asyncio.TimeoutError) as exc:
            print(f"A message to {name} did not go out ({exc}); it is sent again later.", file=sys.stderr)

    def last_submission(self, name: str, subs: dict[str, dict] | None = None) -> tuple[str, dict] | None:
        mine = [(key, item) for key, item in (self.store.submissions() if subs is None else subs).items()
                if item.get("assignment") == name]
        return mine[-1] if mine else None

    def nudge_text(self, name: str, subs: dict[str, dict] | None = None) -> str:
        left = max(0, round((self.assignments[name]["deadline"] - time.time()) / 60))
        last = self.last_submission(name, subs)
        if last is None:
            state = "nothing is submitted yet"
        else:
            key, sub = last
            state = (f"your last submission `{sub['task']}` is {sub.get('status')} "
                     f"(report: {self.store.layout.evaluations / key / 'report.json'})")
        return (f"You are idle and your assignment is not done: {state}. {left} minutes are left. Keep going: "
                "fix it and submit again, or submit your task if you have not. If only the desk can decide, use `blocked`.")

    async def poll_all(self) -> dict[str, dict | BaseException]:
        """Every working session's state, keyed by assignment name."""
        pairs = [(name, self.actor_id_of(name)) for name, item in self.assignments.items()
                 if item["status"] in ("running", "blocked")
                 and self.store.data["actors"].get(self.actor_id_of(name), {}).get("session")]
        for _, host_id in pairs:
            self.clients.setdefault(host_id, LocalSession(self.store, self.config, host_id))

        async def one(host_id: str) -> dict | BaseException:
            try:
                return await self.clients[host_id].poll()
            except (asyncio.TimeoutError, RuntimeError) as exc:
                return exc
        results = await asyncio.gather(*(one(host_id) for _, host_id in pairs))
        return dict(zip((name for name, _ in pairs), results))

    async def tend(self) -> bool:
        """Poll every running assignment; returns whether any is working. The run's submissions are
        read once a round and shared by every assignment's checks."""
        for name, item in list(self.assignments.items()):
            if item.get("ending"):
                await self.end(name, item["ending"]["status"], item["ending"]["note"])
        _, accepted = self.accepted()
        rnd = Round(now=time.time(), accepted=accepted, open_ids={item["id"] for item in self.open_directions()},
                    live=self.evaluating(), states=await self.poll_all(), subs=self.store.submissions())
        alive = False
        for name, item in list(self.assignments.items()):
            if item["status"] in ("running", "blocked") and not item.get("ending"):
                alive = await self.tend_one(name, item, rnd) or alive
        self.store.save()
        return alive

    async def tend_one(self, name: str, item: dict, rnd: Round) -> bool:
        """One assignment's round, in order: ended or set to wait for the desk, warned, its session
        polled, its wait for the desk, its turn's outcome. Returns whether it is working."""
        host_id = self.actor_id_of(name)
        actor = self.store.data["actors"].setdefault(host_id, {})
        self.clients.setdefault(host_id, LocalSession(self.store, self.config, host_id))
        if await self.settled(name, item, rnd):
            return False
        self.remind(name, item, rnd)
        state = rnd.states.get(name, IDLE)
        if isinstance(state, BaseException):
            return await self.unanswered(name, actor, state)
        actor.pop("slow_rounds", None)
        if observe(actor, state) == "running":
            if self.clients[host_id].live and Thread(self.store.root, host_id).pending():
                await self.deliver_now(name)  # it reads it at its next step
            return True
        thread = Thread(self.store.root, host_id)
        waiting = await self.waiting(name, item, thread, rnd)
        if waiting is not None:
            return waiting
        return await self.after_turn(name, item, actor, thread, state, rnd)

    async def settled(self, name: str, item: dict, rnd: Round) -> bool:
        """Ends the assignment, or sets it to wait for the desk, when its round calls for it: its task
        was accepted, its direction closed, the desk ended it, its revisions are used up, or its
        grace after the backstop is over. Returns whether it did."""
        settings = self.config.assignments
        if name in rnd.accepted:
            if follow := self.can_continue_session(name, item, rnd):
                await self.handoff_to_next(name, follow)
                return True
            await self.finish(name, "done", "Your task was accepted: this assignment is complete. Stop now; the session ends.",
                              "accepted")
            return True
        if item["direction"] not in rnd.open_ids:
            await self.finish(name, "done", "The run has its tasks, or this direction has all it may take or was paused "
                              "by the desk. Stop now; the session ends.", "cancelled",
                              "the run had its target, or its direction its cap")
            return True
        if decision := self.decision(name):
            await self.end_by_desk(name, decision)
            return True
        limit = planner.revision_limit(item, self.config)
        if item["status"] == "running" and name not in rnd.live and planner.revisions(self.store, name, rnd.subs) >= limit:
            if item.get("granted", 0) >= settings.extra_revisions:
                await self.finish(name, "done", f"Your {limit} revisions were evaluated and none was accepted and counted: "
                                  "this assignment ends. Record with `trajevo note` what the next assignment should know.",
                                  "unfinished", f"its {limit} revisions were not accepted and counted")
            else:
                await self.hold(name, rnd.now)
            return True
        # The grace runs from the warning, however late a resumed supervisor gives it.
        if item["status"] == "running" and item.get("warned_at") and rnd.now >= item["warned_at"] + settings.grace_minutes * 60:
            await self.end(name, "unfinished", "it was still at work at the backstop")
            return True
        return False

    def remind(self, name: str, item: dict, rnd: Round) -> None:
        """The backstop's warning, and the one reminder to hand something in."""
        settings = self.config.assignments
        if item["status"] == "running" and rnd.now >= item["deadline"] and not item.get("warned_at"):
            item["warned_at"] = rnd.now
            self.tell(name, "deadline", "This session has run very long. Submit the task you have now (an evaluation goes "
                      "on after this session ends) and start nothing new; the session ends in a few minutes.")
        if (item["status"] == "running" and not item.get("reminded") and self.last_submission(name, rnd.subs) is None
                and rnd.now >= item["started_at"] + settings.remind_minutes * 60):
            item["reminded"] = True
            self.tell(name, "reminder", f"{settings.remind_minutes:.0f} minutes in and nothing handed in yet. Get a "
                      "version through `trajevo check` and submit it now: the report shows what to improve, and you "
                      f"have {settings.max_revisions} revisions.")

    async def unanswered(self, name: str, actor: dict, exc: BaseException) -> bool:
        """A session that did not answer its poll: tried again, and ended after SLOW_ROUNDS in a row."""
        actor["slow_rounds"] = actor.get("slow_rounds", 0) + 1
        if actor["slow_rounds"] >= SLOW_ROUNDS:  # this session is lost, not the producer's doing; others go on
            await self.end(name, "cancelled", f"its session stopped answering ({type(exc).__name__}: {exc})")
            return False
        print(f"The session of {name} did not answer ({type(exc).__name__}: {exc}); trying again.", file=sys.stderr)
        return True

    async def waiting(self, name: str, item: dict, thread: Thread, rnd: Round) -> bool | None:
        """An assignment waiting for the desk: for its decision on used-up revisions, or blocked on a
        question. Returns whether it is working, or None when it is not waiting."""
        settings = self.config.assignments
        if item.get("deciding") and not thread.pending():
            if rnd.now < item["deciding"]["since"] + settings.decide_minutes * 60:
                return True  # the run waits for the decision, or for its default
            if not item["deciding"].get("near_miss"):  # the desk said nothing: the default
                await self.end(name, "unfinished", f"its {planner.revision_limit(item, self.config)} revisions were not accepted")
                return False
            self.tell(name, "user", planner.retry_advice(self.store, name))
        if item.get("deciding") and thread.pending():  # the desk went on (or the default did): one revision more
            item.pop("deciding")
            item["granted"] = item.get("granted", 0) + 1
        if item["status"] != "blocked":
            return None
        if item.get("outage"):
            return await self.outage_wait(name, item, rnd)
        # The desk answered: the same session works on, with its time back, once a place is free.
        if thread.pending() and planner.working(self.store) < self.store.load(self.config)["producers"]:
            (self.store.assignment_dir(name) / ".trajevo/status.json").unlink(missing_ok=True)
            self.store.data["actors"][self.actor_id_of(name)].pop("declared", None)
            item["deadline"] += rnd.now - item.pop("blocked_at", rnd.now)
            item["status"] = "running"
            await self.deliver_now(name)
            return True
        return False

    async def after_turn(self, name: str, item: dict, actor: dict, thread: Thread, state: dict, rnd: Round) -> bool:
        """An idle session after its turn: resumed after a failure, ended when it gave up or failed
        again and again, set to wait when it asked the desk, nudged when it went quiet. Returns
        whether it is working."""
        host_id = self.actor_id_of(name)
        resumed = resume_after_failure(thread, self.store.root, host_id, actor)
        if resumed is None and state["status"] == "error":  # the turn's process ended without a result
            resumed = resume_after_error(thread, actor, state.get("turn"), state.get("last_error"))
        if resumed is None and state["status"] == "idle":
            actor.pop("model_errors", None)  # a turn ended well: the count is of failures in a row
            outage = self.store.data.get("outage")
            if outage and actor.pop("probe", None):  # the session tried again since it began did well
                self.store.data.pop("outage")
                print(f"The model service answers again ({name}'s turn ended well); waiting sessions go on.", flush=True)
        if resumed == "exhausted" and self.outage(name, rnd.now):
            # Most sessions fail at once: the service is down. This one waits, its place freed.
            await self.retire(name)
            actor.pop("model_errors", None)
            actor.pop("probe", None)
            item.update(status="blocked", blocked_at=rnd.now, outage=True)
            return False
        if resumed == "exhausted":
            # The model service or the session's process failed, not the producer: it is not
            # counted against the direction (no pause, no saturation), and its place is offered again.
            actor["failed"] = "its turns failed several times in a row"
            await self.end(name, "cancelled", actor["failed"])
            return False
        declared = self.declared(name)
        if declared and thread.pending():  # answered before the declaration was seen: it is spent
            (self.store.assignment_dir(name) / ".trajevo/status.json").unlink(missing_ok=True)
            declared = None
        if declared:
            actor["declared"] = declared
            if declared["status"] == "blocked":
                item.update(status="blocked", blocked_at=rnd.now)  # its place goes to other work meanwhile
            else:
                await self.end(name, "unfinished", f"it gave up: {declared.get('note', '')}")
            return False
        last = self.last_submission(name, rnd.subs)
        if last and last[1].get("submitted_at", 0) > actor.get("nudged_after", 0):
            actor["nudges"] = 0  # it submitted since the last check-in: it is working
        if not thread.pending() and name not in rnd.live:
            if actor.get("nudges", 0) >= self.config.budget.author_nudges:
                await self.end(name, "unfinished", "it stopped working before its task was accepted")
                return False
            self.tell(name, "nudge", self.nudge_text(name, rnd.subs))
            actor["nudges"] = actor.get("nudges", 0) + 1
            actor["nudged_after"] = rnd.now
        if thread.pending():
            await self.deliver_now(name)
            return True
        return False

    def outage(self, name: str, now: float) -> bool:
        """Whether the model service is down: another session already waits for it, or most of
        the running sessions' last model calls failed. Marks the run (`outage`) when it is."""
        if self.store.data.get("outage"):
            return True
        actors = self.store.data["actors"]
        running = [other for other, item in self.assignments.items() if item["status"] == "running"]
        failing = [other for other in running if other == name or actors.get(self.actor_id_of(other), {}).get("model_errors")]
        if len(failing) < 2 or len(failing) * 2 <= len(running):  # a strict majority, of two at least
            return False
        self.store.data["outage"] = {"since": now, "probe_at": now + OUTAGE_PROBE_S}
        print(f"Model calls fail in {len(failing)} of {len(running)} sessions: the model service is down. Sessions "
              "that fail again wait for it, and no new assignment starts.", flush=True)
        return True

    async def outage_wait(self, name: str, item: dict, rnd: Round) -> bool:
        """A session waiting for the model service: it goes on when the service answers again (one
        of them is tried every OUTAGE_PROBE_S), with the time it waited given back, and is cancelled
        when the service stays down."""
        outage = self.store.data.get("outage")
        if outage and rnd.now - outage["since"] >= OUTAGE_GIVE_UP_S:
            await self.end(name, "cancelled", "the model service did not answer for hours")
            if not any(item.get("outage") and item["status"] == "blocked" for item in self.assignments.values()):
                self.store.data.pop("outage", None)  # none waits any more: new assignments try again
            return False
        probe = bool(outage) and rnd.now >= outage["probe_at"]
        if outage and not probe:
            return False
        if planner.working(self.store) >= self.store.load(self.config)["producers"]:
            return False
        host_id = self.actor_id_of(name)
        if probe:
            outage["probe_at"] = rnd.now + OUTAGE_PROBE_S
            self.store.data["actors"].setdefault(host_id, {})["probe"] = True
        item["deadline"] += rnd.now - item.pop("blocked_at", rnd.now)
        item.pop("outage")
        item["status"] = "running"
        self.store.data["actors"].get(host_id, {}).pop("nudges", None)  # quiet while the service was down, not idle
        thread = Thread(self.store.root, host_id)
        thread.queue("resume", "The model service failed for a while and this session waited for it. Nothing you did "
                     "caused it and your work so far is kept: continue where you left off.",
                     self.store.data["actors"].get(host_id, {}).get("epoch", 1))
        await self.deliver_now(name)
        return True

    def export(self, force: bool = False) -> dict:
        """Every EXPORT_EVERY_S the export is brought up to date: written again when what it is made
        of changed (`export_inputs`), else only the usage counts are. `force` (the run stopping)
        writes the final export, every verdict file checked against the ledger."""
        path = self.store.layout.export / "summary.json"
        now = time.monotonic()
        if force or now - self.exported_at > EXPORT_EVERY_S:
            self.exported_at = now
            inputs = export_inputs(self.store, self.config)
            if force or not path.is_file() or inputs != self.export_made[0] or now - self.export_made[1] > EXPORT_REFRESH_S:
                try:
                    summary = export_run(self.store, self.config, final=force)
                except PermissionError as exc:
                    if force:
                        raise
                    print(f"Periodic export deferred ({type(exc).__name__}: {exc}); will retry next round.", file=sys.stderr)
                    return read_json(path) if path.is_file() else {}
                self.export_made = (inputs, now)
                return summary
            try:
                usage_report(self.store)
            except PermissionError as exc:
                print(f"Periodic usage update deferred ({type(exc).__name__}: {exc}); will retry next round.", file=sys.stderr)
        return read_json(path) if path.is_file() else export_run(self.store, self.config)

    def adopt(self) -> None:
        """Assignments of an earlier supervisor go on in their sessions, with the time they were
        stopped given back; continuing the run is the go-ahead to resume and check in again."""
        now = time.time()
        for name, item in self.assignments.items():
            if item["status"] not in ("new", "running", "blocked"):
                continue
            host_id = self.actor_id_of(name)
            actor = self.store.data["actors"].get(host_id)
            if actor is None:  # its launch never got as far as a session: the place is offered again
                self.settle(name, "cancelled", "its launch was cut off")
                continue
            if "stopped_at" in item:
                stopped = item.pop("stopped_at")
                if item["status"] != "blocked":  # a blocked one gets its whole wait back when answered
                    item["deadline"] = item.get("deadline", now) + now - stopped
            if item["status"] == "new":
                item["status"] = "running"
            for field in ("model_errors", "failed", "nudges"):
                actor.pop(field, None)
            self.clients[host_id] = LocalSession(self.store, self.config, host_id)

    async def run(self) -> dict:
        started, before = time.monotonic(), self.store.data.get("elapsed_s", 0)
        await self.deployment.gateway()
        self.adopt()
        self.store.data["status"] = "producing"
        self.store.save()
        try:
            while True:
                elapsed = before + time.monotonic() - started
                self.store.data["elapsed_s"] = elapsed
                if (self.store.layout.stop).exists():
                    self.store.data["status"] = "stopped"
                    break
                if self.config.budget.seconds is not None and elapsed >= self.config.budget.seconds:
                    self.store.data["status"] = "budget_exhausted"
                    break
                if self.store.directions() and sum(self.progress().values()) >= self.store.target():
                    self.store.data["status"] = "completed"
                    break
                alive = await self.tend()
                launched = await self.fill()
                if not alive and not launched and not evaluating(self.store):
                    # Every session is idle with nothing left to tell it, no direction can take a
                    # new assignment (done, paused or waiting for the desk), and nothing is being
                    # evaluated.
                    self.store.data["status"] = "incomplete"
                    break
                self.export()
                await asyncio.sleep(self.config.sessions.poll_s)
        finally:
            completed = self.store.data["status"] == "completed"
            for name in list(self.clients):
                await self.retire(name)
                for asgn_id, asgn in self.assignments.items():
                    if self.actor_id_of(asgn_id) == name and asgn.get("status") in ("running", "blocked"):
                        if completed:  # nothing is left for it: it does not wait to be resumed
                            self.settle(asgn_id, "cancelled", "the run was complete")
                        else:
                            asgn["stopped_at"] = time.time()
            self.store.data["elapsed_s"] = before + time.monotonic() - started
            self.store.save()
            self.keep()  # also when the run is stopped or interrupted: what it accepted so far is kept
        return self.export(force=True)

    def keep(self) -> None:
        """Add what the run made to the project's library, for later runs to start from."""
        from trajevo.production.library import Library, project_of
        try:
            added = Library(project_of(self.store)).add(self.store.root)
            print(f"Library: {added['added']}", flush=True)
        except Exception as exc:  # the run's own result stands; `trajevo library add` tries again
            print(f"The run could not be added to the library ({type(exc).__name__}: {exc}).", file=sys.stderr)


def session_env(project: str, config_path: str) -> dict[str, str]:
    return {"TRAJEVO_PROJECT": project, "TRAJEVO_CONFIG": config_path}


def dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)
