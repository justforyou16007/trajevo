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

from trajevo.agents.deployment import ADOPT_SKILLS, ASSETS, BUILD_SKILLS, DERIVE_SKILLS, Deployment
from trajevo.agents.host import host_session
from trajevo.agents.local import LocalSession
from trajevo.agents.threads import Thread, deliver, log_name, observe, resume_after_error, resume_after_failure
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, remove_tree, write_inside, write_text
from trajevo.core.secrets import redact
from trajevo.core.state import Store
from trajevo.data.export import export_run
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
SESSIONS = {"build": (BUILD_SKILLS, "builder"), "derive": (DERIVE_SKILLS, "deriver"), "adopt": (ADOPT_SKILLS, "adopter")}
# Rounds in a row a session may fail to answer (a busy machine) before its assignment is ended.
SLOW_ROUNDS = 10
EXPORT_EVERY_S = 120
BRIEF = ("Your role is in CLAUDE.md / AGENTS.md in this workspace and your assignment in assignment.md. "
         "Read them, then make the task the assignment asks for, check it and submit it.")


class Supervisor:
    def __init__(self, store: Store, config: Config, command: str, env: dict[str, str]):
        self.store, self.config, self.command, self.env = store, config, command, env
        self.deployment = Deployment(store, config)
        self.clients: dict[str, LocalSession] = {}
        self.exported_at = 0.0
        self.counted: tuple[tuple | None, dict[str, int], set[str]] = (None, {}, set())

    def redact(self, text: str) -> str:
        return redact(self.store.root, text, self.config)

    @property
    def assignments(self) -> dict[str, dict]:
        return self.store.data.setdefault("assignments", {})

    def accepted(self) -> tuple[dict[str, int], set[str]]:
        """Tasks this run made per direction (seeds handed in again are not counted) and the
        assignments whose work is done: a task accepted and counted, or a seed handed in again (a
        task the student found easy leaves its assignment at work); counted again when the ledger
        grows."""
        path = self.store.root / "ledger.jsonl"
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
        Thread(self.store.root, assignment).queue(kind, body, 1)

    # Starting and ending assignments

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
        origin = f", from {item['parent_task']}" if item.get("parent") else f", seed {item['seed']}" if item.get("seed") else ""
        print(f"Assignment {name} ({item['kind']}{origin}): {actor['workspace']}", flush=True)

    async def retire(self, name: str) -> bool:
        """Stop an assignment's session; whether it stopped."""
        if name not in self.clients and name not in self.store.data["actors"]:
            return True  # its session was never made
        client = self.clients.pop(name, None) or LocalSession(self.store, self.config, name)
        try:
            await client.stop()
            return True
        except Exception as exc:
            self.clients[name] = client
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
            handed = self.store.root / "evaluations" / key / "handed.json"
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
            print(f"Assignment {name} ended {status}" + (f": {note[:200]}" if note else ""), flush=True)
            # Its session's home (CLI settings, the CLI's own copy of the conversation) only served
            # to resume it; the session's events stay in private/sessions/.
            remove_tree(self.store.root / "private/homes" / name)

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
        for item in planner.plan_next(self.store, self.config, members=members):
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
        self.store.save()
        return started

    async def deliver_now(self, name: str) -> None:
        actor, client = self.store.data["actors"].get(name), self.clients.get(name)
        if actor is None or client is None:
            return
        try:
            await deliver(Thread(self.store.root, name), client, actor, self.store.root / "outbox" / name, redact=self.redact)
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
                     f"(report: {self.store.root / 'evaluations' / key / 'report.json'})")
        return (f"You are idle and your assignment is not done: {state}. {left} minutes are left. Keep going: "
                "fix it and submit again, or submit your task if you have not. If only the desk can decide, use `blocked`.")

    async def poll_all(self) -> dict[str, dict | BaseException]:
        """Every working session's state."""
        names = [name for name, item in self.assignments.items()
                 if item["status"] in ("running", "blocked") and self.store.data["actors"].get(name, {}).get("session")]
        for name in names:
            self.clients.setdefault(name, LocalSession(self.store, self.config, name))

        async def one(name: str) -> dict | BaseException:
            try:
                return await self.clients[name].poll()
            except (asyncio.TimeoutError, RuntimeError) as exc:
                return exc
        return dict(zip(names, await asyncio.gather(*(one(name) for name in names))))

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
        actor = self.store.data["actors"].setdefault(name, {})
        self.clients.setdefault(name, LocalSession(self.store, self.config, name))
        if await self.settled(name, item, rnd):
            return False
        self.remind(name, item, rnd)
        state = rnd.states.get(name, IDLE)
        if isinstance(state, BaseException):
            return await self.unanswered(name, actor, state)
        actor.pop("slow_rounds", None)
        if observe(actor, state) == "running":
            if self.clients[name].live and Thread(self.store.root, name).pending():
                await self.deliver_now(name)  # it reads it at its next step
            return True
        thread = Thread(self.store.root, name)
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
                await self.finish(name, "done", f"Your {limit} revisions were evaluated and none was accepted: this "
                                  "assignment ends. Record with `trajevo note` what the next assignment should know.",
                                  "unfinished", f"its {limit} revisions were not accepted")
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
            self.tell(name, "user", "Your revision came close, so you get one more. Read its report, fix what failed "
                      "(make the task shorter or clearer rather than adding to it) and submit again.")
        if item.get("deciding") and thread.pending():  # the desk went on (or the default did): one revision more
            item.pop("deciding")
            item["granted"] = item.get("granted", 0) + 1
        if item["status"] != "blocked":
            return None
        # The desk answered: the same session works on, with its time back, once a place is free.
        if thread.pending() and planner.working(self.store) < self.store.load(self.config)["producers"]:
            (self.store.assignment_dir(name) / ".trajevo/status.json").unlink(missing_ok=True)
            self.store.data["actors"][name].pop("declared", None)
            item["deadline"] += rnd.now - item.pop("blocked_at", rnd.now)
            item["status"] = "running"
            await self.deliver_now(name)
            return True
        return False

    async def after_turn(self, name: str, item: dict, actor: dict, thread: Thread, state: dict, rnd: Round) -> bool:
        """An idle session after its turn: resumed after a failure, ended when it gave up or failed
        again and again, set to wait when it asked the desk, nudged when it went quiet. Returns
        whether it is working."""
        resumed = resume_after_failure(thread, self.store.root, name, actor)
        if resumed is None and state["status"] == "error":  # the turn's process ended without a result
            resumed = resume_after_error(thread, actor, state.get("turn"), state.get("last_error"))
        if resumed is None and state["status"] == "idle":
            actor.pop("model_errors", None)  # a turn ended well: the count is of failures in a row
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

    def export(self, force: bool = False) -> dict:
        if force or time.monotonic() - self.exported_at > EXPORT_EVERY_S:
            self.exported_at = time.monotonic()
            return export_run(self.store, self.config)
        path = self.store.root / "export/summary.json"
        return read_json(path) if path.is_file() else export_run(self.store, self.config)

    def adopt(self) -> None:
        """Assignments of an earlier supervisor go on in their sessions, with the time they were
        stopped given back; continuing the run is the go-ahead to resume and check in again."""
        now = time.time()
        for name, item in self.assignments.items():
            if item["status"] not in ("new", "running", "blocked"):
                continue
            actor = self.store.data["actors"].get(name)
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
            self.clients[name] = LocalSession(self.store, self.config, name)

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
                if (self.store.root / "private/stop").exists():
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
                if self.assignments.get(name, {}).get("status") in ("running", "blocked"):
                    if completed:  # nothing is left for it: it does not wait to be resumed
                        self.settle(name, "cancelled", "the run was complete")
                    else:
                        self.assignments[name]["stopped_at"] = time.time()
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
