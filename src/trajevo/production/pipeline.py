"""Production policy over Paseo sessions and native Harbor jobs."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path
import shutil
import sys
import re
import time

from trajevo.agents import notes
from trajevo.core.config import Config, ConfigError
from trajevo.agents.deployment import AGENT_OUTBOX, ASSETS, Deployment, outbox
from trajevo.data.export import export_run, trajectory
from trajevo.core.fsutil import is_link, read_json, write_inside, write_json, write_text
from trajevo.evaluation.harbor import Harbor, validate_task
from trajevo.evaluation.leakage import check_task
from trajevo.agents.paseo import Paseo
from trajevo.production.prepare import handoff_author, prepare, reference_index
from trajevo.core.secrets import redact, run_secrets
from trajevo.core.state import Store
from trajevo.agents.notes import task_ref
from trajevo.production.targets import scenario_targets
from trajevo.agents.threads import Thread, deliver, failed_call, observe, report_body, resume_after_failure
from trajevo.data.trajectory import build_segments, render_transcript

# Solver transcripts keep the task start and the end where rollouts usually fail.
TRANSCRIPT_HEAD, TRANSCRIPT_TAIL = 20_000, 180_000
IDLE = {"status": "idle", "pending_permissions": []}
# Rounds in a row an author's Paseo may answer too slowly (a busy Docker engine) before the run stops.
SLOW_ROUNDS = 10
AUTHOR_FOOTER = """## Your notes pack

{pack}

## Continue
- Record problems, ideas and lessons with `trajevo-notes` (see CLAUDE.md); this pack is rebuilt from them.
- Submit with `trajevo-task tasks/<name>`; it returns at once and the report arrives as a host message.
- Nothing more to do for this scene: `trajevo-task --status done --note "<why>"`. Cannot progress: `--status blocked`."""


def brief_body(epoch: int) -> str:
    if epoch == 1:
        return ("Your role is in CLAUDE.md / AGENTS.md in this workspace. Read request.json, feedback.md and your "
                "materials, then design, check and submit tasks for this scene.")
    return (f"This is session {epoch} for this scene; the previous session ended. Your workspace, notes "
            "(notes/notes.md) and earlier host messages (.trajevo/host/inbox/) are kept. Continue from the notes pack "
            "below; do not resubmit tasks whose latest revision is already accepted.")


def describe(submission: dict) -> str:
    """One line on why a revision has its status, for the author's pack."""
    status = submission.get("status")
    if status in (None, "evaluating", "accepted"):
        return status or "evaluating"
    if status == "infrastructure_error":
        return "infrastructure error; the operator resumes this revision"
    if not (submission.get("check") or {}).get("passed", True):
        return "source check failed"
    evaluation = submission.get("evaluation") or {}
    review = evaluation.get("review") or {}
    if review.get("graded") and not review.get("passed"):
        return "review failed: " + ", ".join(item["criterion"] for item in review.get("failed", []))
    if evaluation.get("oracle") and not evaluation["oracle"].get("passed"):
        return "reference solution failed"
    if (evaluation.get("nop") or {}).get("passed"):
        return "nop passed: the tests do not require the work"
    attempts = evaluation.get("attempts", [])
    if any(attempt.get("passed") for attempt in attempts):
        return "solver passed; trajectory rejected: " + "; ".join(
            problem for attempt in attempts for problem in attempt.get("trajectory_problems", []))
    return "solver failed (scores " + ", ".join(str(attempt.get("score")) for attempt in attempts) + ")"


class Pipeline:
    def __init__(self, store: Store, config: Config):
        self.store, self.config = store, config
        self.deployment = Deployment(store, config)
        self.harbor = Harbor(store, config, self.deployment)
        # Each author has at most `harbor.concurrency` evaluations, and so Harbor environments, at a time.
        self.limits: dict[str, asyncio.Semaphore] = {}
        # Stopped author containers retain their sessions, workspaces and pending messages.
        self.retired: set[str] = set()
        self.restored_authors = False
        # A failed model service pauses only its author until an explicit continue.
        self.failed_authors: set[str] = set()
        self.revisions: dict[str, asyncio.Lock] = {}
        self.attempted: set[str] = set()
        self.infrastructure_failed = False
        self.summary: dict = {}  # the latest export, which says how far each scene is

    async def start(self) -> None:
        await self.harbor.preflight()
        await self.deployment.gateway()

    async def submit_file(self, scene: str, path: Path) -> dict:
        try:
            request = read_json(path)
        except (ValueError, OSError) as exc:
            return {"status": "invalid", "budget_counted": False, "retryable": False,
                    "error": self.redact(str(exc)), "accepted": False}
        return await self.submit(scene, request)

    def record_job(self, request_id: str, job: asyncio.Task) -> None:
        try:
            report = job.result()
        except Exception as exc:
            report = {"status": "infrastructure_error", "retryable": True, "budget_counted": False,
                      "error": self.redact(f"{type(exc).__name__}: {exc}"), "diagnostics": self.diagnostics(exc), "accepted": False}
        scene, name = request_id.split("/")
        write_json(outbox(self.store, scene) / "reports" / (name + ".json"), report)
        self.store.data.setdefault("requests", {})[request_id] = report
        self.infrastructure_failed |= bool(report.get("retryable"))
        self._tell(scene, "report", report_body(request_id, self._requested_task(scene, name), report))

    def _requested_task(self, scene: str, name: str) -> str:
        try:
            return task_ref(read_json(self.store.root / "work" / scene / ".trajevo/requests" / f"{name}.json").get("task", "?"))
        except (OSError, ValueError, AttributeError):
            return "?"

    def _tell(self, actor_id: str, kind: str, body: str) -> None:
        actor = self.store.data["actors"].get(actor_id)
        if actor is not None:  # operator-run evaluations have no author to tell
            Thread(self.store.root, actor_id).queue(kind, body, actor.get("epoch", 1))

    async def submit(self, scene: str, request: dict) -> dict:
        try:
            if not isinstance(request, dict) or not isinstance(request.get("task"), str):
                raise ValueError("request requires a task directory")
            if not isinstance(request.get("simulated_user", False), bool):
                raise ValueError("simulated_user must be a JSON boolean")
            if request.get("persona") is not None and not isinstance(request["persona"], str):
                raise ValueError("persona must be a relative file path")
            source = self.store.task(scene, request["task"])
            slug = re.sub(r"[^a-z0-9_-]", "-", source.name.lower()).strip("-") or "task"
            mode = {"simulated_user": request.get("simulated_user", False), "persona": request.get("persona")}
            key, snapshot = self.store.snapshot(source, scene, slug, mode)
            if problems := await self.harbor.lint(snapshot):
                raise ValueError("harbor lint: " + "; ".join(problems))
            validate_task(snapshot, self.config)
            for file in snapshot.rglob("*"):
                if file.is_file() and any(secret.encode() in file.read_bytes() for secret in run_secrets(self.store.root, self.config)):
                    raise ValueError("submitted task contains an execution credential")
            persona = mode["persona"]
            if persona and (not (snapshot / persona).resolve().is_relative_to(snapshot.resolve()) or not (snapshot / persona).is_file()):
                raise ValueError("persona must be a file within the submitted task")
        except (ValueError, FileNotFoundError, NotADirectoryError, KeyError) as exc:
            return {"status": "invalid", "budget_counted": False, "retryable": False,
                    "error": self.redact(str(exc)), "accepted": False}
        async with self.revisions.setdefault(key, asyncio.Lock()):
            return await self.evaluate_submission(scene, key, snapshot, mode, request["task"])

    async def evaluate_submission(self, scene: str, key: str, snapshot: Path, mode: dict, task: str = "") -> dict:
        async with self.limits.setdefault(scene, asyncio.Semaphore(self.config.harbor.concurrency)):
            progress = export_run(self.store, self.config)
            submission = self.store.data["submissions"].get(key)
            # Return durable evidence before checking limits. A duplicate never buys work.
            cached_result = submission and submission.get("status") in ("accepted", "rejected", "infrastructure_error")
            retry = submission and submission.get("status") == "infrastructure_error" and self.harbor.retry_failed and key not in self.attempted
            if not cached_result or retry:
                if progress["target_reached"]:
                    return {"target_reached": True, "remaining_trajectories": 0}
                resuming = submission and submission.get("status") == "evaluating"
                if not resuming and self._out_of_submissions():
                    return {"budget_exhausted": True}
                if not resuming and self.store.checked_revisions(scene, task_ref(task)) > self.config.budget.revisions_per_task:
                    return {"status": "revision_limit", "task": key, "budget_counted": False, "retryable": False, "accepted": False,
                            "error": f"`{task_ref(task)}` has used all its {self.config.budget.revisions_per_task} revisions; "
                                     "design a new, independent task instead"}
            if not submission:
                submission = {"scene": scene, "snapshot": str(snapshot), "mode": mode, "task": task_ref(task)}
                self.store.data["submissions"][key] = submission
            if not cached_result or retry:
                self.attempted.add(key)
                submission["status"] = "evaluating"  # reserve synchronously before any await
                submission.pop("error", None)
                self.store.save()
                try:
                    persona = mode["persona"]
                    check = check_task(snapshot, reference_index(self.store, self.config), self.config.leakage, [persona] if persona else ())
                    submission["check"] = check
                    if check["passed"]:
                        evaluation = await self.harbor.evaluate(key, snapshot, user=mode["simulated_user"], persona=persona)
                        for attempt in evaluation["attempts"]:
                            if attempt["graded"] and attempt["passed"]:
                                segments, problems = trajectory(attempt, self.config, run_secrets(self.store.root, self.config))
                                attempt["trajectory_problems"] = problems or ([] if segments else ["no trainable context"])
                        evaluation["accepted"] = evaluation["accepted"] and any(
                            a["passed"] and not a.get("trajectory_problems") for a in evaluation["attempts"])
                        submission["evaluation"] = evaluation
                        stages = [evaluation.get(name) for name in ("review", "oracle", "nop")] + evaluation["attempts"]
                        ungraded = any(not stage.get("graded") for stage in stages if stage)
                        submission["status"] = "accepted" if evaluation["accepted"] else ("infrastructure_error" if ungraded else "rejected")
                    else:
                        submission["status"] = "rejected"
                except Exception as exc:
                    submission.update(status="infrastructure_error", error=self.redact(f"{type(exc).__name__}: {exc}"), diagnostics=self.diagnostics(exc))
                finally:
                    self.store.save()
            summary = export_run(self.store, self.config)
            return {"task": key, "check": submission.get("check"), "evaluation": self.public_evaluation(submission, key),
                    "status": submission["status"], "budget_counted": submission["status"] != "infrastructure_error",
                    "retryable": submission["status"] == "infrastructure_error",
                    "revisions_left": max(0, self.config.budget.revisions_per_task + 1 - self.store.checked_revisions(scene, task_ref(task))),
                    **{k: submission[k] for k in ("error", "diagnostics") if k in submission},
                    "target_reached": summary["target_reached"], "remaining_trajectories": summary["remaining_trajectories"]}

    def redact(self, text: str) -> str:
        return redact(self.store.root, text, self.config)

    def public_evaluation(self, submission: dict, key: str) -> dict:
        evaluation = submission.get("evaluation", {})
        result = {}
        if review := evaluation.get("review"):
            result["review"] = {"graded": review["graded"], "passed": review["passed"],
                "failed": [{**item, "explanation": self.redact(item["explanation"])} for item in review.get("failed", [])],
                **({"problem": self.redact(review["problem"])} if review.get("problem") else {})}
        for name in ("oracle", "nop"):
            if evaluation.get(name):
                result[name] = self.public_attempt(evaluation[name])
        result["attempts"] = [{**self.public_attempt(attempt), **self.transcript(submission["scene"], key, index, attempt)}
                              for index, attempt in enumerate(evaluation.get("attempts", []))]
        return {**result, "accepted": evaluation.get("accepted", False), "pass_rate": evaluation.get("pass_rate")}

    def transcript(self, scene: str, key: str, index: int, attempt: dict) -> dict:
        """Write a graded solver rollout into its author's workspace, so revisions follow real failures."""
        log = Path(attempt.get("log", ""))
        if not attempt.get("graded") or not log.is_file():
            return {}
        relative = f"rollouts/{key}/solver-{index + 1:03}.md"
        try:
            segments = build_segments(log, self.config.export.compaction_markers)
            text = self.redact(render_transcript(segments))
        except Exception as exc:  # a malformed recording must not hide the verdict
            return {"transcript_error": self.redact(f"{type(exc).__name__}: {exc}")[-500:]}
        if not segments:
            return {"transcript_error": "no completed model call was recorded for this attempt"}
        if len(text) > TRANSCRIPT_HEAD + TRANSCRIPT_TAIL:
            omitted = len(text) - TRANSCRIPT_HEAD - TRANSCRIPT_TAIL
            text = f"{text[:TRANSCRIPT_HEAD]}\n\n…[{omitted} characters omitted]…\n\n{text[-TRANSCRIPT_TAIL:]}"
        try:
            path = outbox(self.store, scene) / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file() or path.read_bytes() != text.encode("utf-8"):
                write_text(path, text)
        except OSError as exc:  # publication failure must not hide the verdict
            return {"transcript_error": self.redact(f"{type(exc).__name__}: {exc}")[-500:]}
        return {"transcript": f"{AGENT_OUTBOX.removeprefix('/workspace/')}/{relative}"}

    def public_attempt(self, attempt: dict) -> dict:
        result = {k: v for k, v in attempt.items() if k not in ("job", "trial", "log")}
        if attempt.get("trial"):
            file = Path(attempt["trial"]) / "verifier/test-stdout.txt"
            if file.exists():
                result["verifier_feedback"] = self.redact(file.read_text(encoding="utf-8", errors="replace"))[-5000:]
        return result

    def diagnostics(self, exc: Exception) -> str:
        return self.redact("\n".join(getattr(exc, "__notes__", [])))[-4000:]

    def _time_up(self, elapsed: float) -> bool:
        return self.config.budget.seconds is not None and elapsed >= self.config.budget.seconds

    def _exhausted(self, elapsed: float, stopped: bool) -> bool:
        return stopped or self._time_up(elapsed) or self._out_of_submissions()

    def _out_of_submissions(self) -> bool:
        limit = self.config.budget.submissions
        return limit is not None and self.store.used_submissions() >= limit

    def _scene_progress(self, scene_id: str) -> tuple[int, int | None]:
        """Qualifying trajectories of one scene and how many the plan gives it."""
        scene = (self.summary.get("scenarios") or {}).get(scene_id) or {}
        return scene.get("actual", 0), scene.get("expected")

    def _scene_closed(self, scene_id: str) -> bool:
        """Whether a scene reached its share of the target, so its author is done; an operator
        message still waiting for it keeps it open."""
        actual, expected = self._scene_progress(scene_id)
        return expected is not None and actual >= expected and not any(
            message["kind"] == "user" for message in Thread(self.store.root, scene_id).pending())

    def _facts(self, scene_id: str, summary: dict) -> dict:
        """Host-owned results for one scene; authors never supply these."""
        latest: dict[str, tuple[str, dict]] = {}
        for key, submission in self.store.data["submissions"].items():
            if submission.get("scene") == scene_id and submission.get("task"):
                latest[submission["task"]] = (key, submission)
        actual, expected = self._scene_progress(scene_id)
        limit = self.config.budget.submissions
        return {"progress": f"target {self.store.data['target']} · qualifying {summary.get('n_trajectories', 0)}"
                            + (f" · this scene {actual}/{expected}" if expected is not None else "")
                            + (f" · submissions left {max(0, limit - self.store.used_submissions())}" if limit is not None else ""),
                "tasks": [{"task": task, "revision": key, "status": submission.get("status", "evaluating"),
                           "detail": describe(submission)} for task, (key, submission) in latest.items()]}

    def _notes(self, scene_id: str) -> dict:
        root = self.store.root / "work" / scene_id / "notes"
        if is_link(root) or is_link(root / "events.jsonl"):
            return {}
        return notes.load(root)

    def _declared(self, scene_id: str) -> str | None:
        """An author's own `done` or `blocked` declaration, which stops check-ins."""
        actor = self.store.data["actors"].get(scene_id)
        if actor is None:
            return None
        path = self.store.root / "work" / scene_id / ".trajevo/status.json"
        try:
            data = {} if is_link(path) or not path.is_file() else read_json(path)
        except (OSError, ValueError):
            data = {}
        status = data.get("status") if isinstance(data, dict) else None
        if status in ("done", "blocked"):
            actor["declared"] = {"status": status, "note": notes.clean(data.get("note", ""), 300)}
            return status
        actor.pop("declared", None)
        return None

    def _footer(self, scene_id: str, summary: dict) -> str:
        facts = self._facts(scene_id, summary)
        write_json(outbox(self.store, scene_id) / "facts.json", facts)  # for the author's `trajevo-notes show`
        try:
            others = {scene["id"]: self._notes(scene["id"]) for scene in self.store.data["scenes"] if scene["id"] != scene_id}
            pack = notes.render_pack(self._notes(scene_id), facts, others)
        except Exception as exc:  # notes are optional memory; reports must still go out
            print(f"warning: notes of {scene_id} could not be rendered: {exc}", file=sys.stderr, flush=True)
            pack = notes.render_pack({}, facts)
        return AUTHOR_FOOTER.format(pack=pack)

    def _finished(self, scene_id: str, jobs: dict) -> bool:
        """Whether a scene's author has nothing left to do now: its session worked, no message or
        evaluation waits, and it declared itself done or blocked or was checked in on enough."""
        actor = self.store.data["actors"].get(scene_id)
        if any(request_id.startswith(scene_id + "/") for request_id in jobs):
            return False
        busy = actor and (actor.get("turn") or actor.get("waiting_permission") or actor.get("slow_rounds"))
        if self._scene_closed(scene_id) and not busy:
            return True  # also a scene never started: it has nothing left to do
        if not actor or not actor.get("session") or busy or Thread(self.store.root, scene_id).pending():
            return False
        failed = failed_call(self.store.root, scene_id)
        if failed and failed.get("seq") != actor.get("model_error_seq"):
            return False  # a model error cut its last turn short; it is resumed
        return self._declared(scene_id) is not None or actor.get("nudges", 0) >= self.config.budget.author_nudges

    async def _fill_slots(self, clients: dict[str, Paseo], jobs: dict) -> bool:
        """Run at most `paseo.max_authors` author containers: start, in plan order, the scenes whose
        author has something to do, and restart a stopped author a message is waiting for. A finished
        author gives its place only when another scene is waiting for one. On resume, adopt every live
        author before filling places; excess authors yield as they become idle. Returns whether one started."""
        if not self.restored_authors:
            self.restored_authors = True
            restored = []
            for scene in self.store.data["scenes"]:
                actor = self.store.data["actors"].get(scene["id"])
                if (scene["id"] not in clients and actor and actor.get("location") == "container"
                        and await self.deployment.author_running(scene["id"])):
                    restored.append(scene)
            if restored:
                await self._start_authors(restored, clients)
                return True  # poll all recovered sessions before deciding which can give up a place
        running = [scene_id for scene_id in clients if scene_id not in self.retired]
        waiting = [scene for scene in self.store.data["scenes"]
                   if scene["id"] not in running and scene["id"] not in self.failed_authors
                   and not self._finished(scene["id"], jobs)]
        for scene_id in [s for s in running if self._finished(s, jobs)][:max(0, len(waiting) - self.config.paseo.max_authors + len(running))]:
            if await self._retire(scene_id, clients[scene_id]):
                running.remove(scene_id)
        started = waiting[:max(0, self.config.paseo.max_authors - len(running))]
        for scene in started:
            self.retired.discard(scene["id"])
            await self._start_authors([scene], clients)
        return bool(started)

    async def _retire(self, scene_id: str, client: Paseo) -> bool:
        """Stop an idle author and its container to give its place to another scene; its session,
        workspace and home stay, and a later message starts it again. Returns whether it stopped."""
        try:
            await client.stop()
            await self.deployment.stop_author(scene_id)
        except Exception as exc:  # it keeps its place; production goes on
            print(f"Could not stop the author container of {scene_id}: {exc}", file=sys.stderr)
            return False
        self.retired.add(scene_id)
        return True

    async def _start_authors(self, scenes: list[dict], clients: dict[str, Paseo]) -> None:
        plan = self.store.data["scenes"]
        expectations = scenario_targets([s["id"] for s in plan], self.store.data["target"],
                                        {s["id"]: s.get("expected_trajectories") for s in plan})
        role = (ASSETS / "roles/author.md").read_text(encoding="utf-8")
        reached = export_run(self.store, self.config)["target_reached"]
        for scene in scenes:
            actor = await self.deployment.author(scene["id"], "author")
            handoff_author(self.store, self.config, scene, actor)
            work = Path(actor["workspace"])
            write_json(work / "request.json", {"scene": scene, "feedback": "feedback.md",
                "target_trajectories": expectations[scene["id"]],
                # Each task yields at most this many trajectories, and may be revised this often.
                "trajectories_per_task": self.config.harbor.attempts,
                "tasks_needed": math.ceil(expectations[scene["id"]] / self.config.harbor.attempts),
                "revisions_per_task": self.config.budget.revisions_per_task,
                "global_target": self.store.data["target"], "approved_images": self.config.harbor.approved_images,
                "judge_model": self.config.role("judge").model, "harbor_version": self.config.harbor.version})
            for name in ("CLAUDE.md", "AGENTS.md"):  # standing role, reloaded by the harness every turn
                write_inside(work, name, role)
            epoch = actor.setdefault("epoch", 1)
            if scene["id"] not in clients:  # only the first attachment in this process follows operator go-ahead
                actor.pop("model_errors", None)
                actor.pop("model_error_exhausted", None)
            clients[scene["id"]] = Paseo(self.store, self.config, scene["id"])
            if not reached and not Thread(self.store.root, scene["id"]).has("brief", epoch):
                self._tell(scene["id"], "brief", brief_body(epoch))
            print(f"Author {scene['id']}: {actor['url']}", flush=True)
        self.store.save()

    def _queue(self, scene_id: str, jobs: dict, handled: set, summary: dict, *, closed: str | None, exhausted: bool) -> None:
        """Start queued submissions of one author and record the finished ones."""
        closed = closed or ("this scene already reached its target" if self._scene_closed(scene_id) else None)
        work = self.store.root / "work" / scene_id
        for directory in (work / ".trajevo", work / ".trajevo/requests"):
            if directory.is_symlink() or not directory.resolve().is_relative_to(work.resolve()):
                raise ValueError("submission queue must stay inside the author workspace")
        for path in sorted((work / ".trajevo/requests").glob("*.json")):
            if self.infrastructure_failed:
                break
            if path.is_symlink() or not re.fullmatch(r"[a-zA-Z0-9_-]+", path.stem):
                raise ValueError("invalid submission request path")
            request_id = f"{scene_id}/{path.stem}"
            if request_id in handled or request_id in jobs:
                continue
            if sum(other.startswith(scene_id + "/") for other in jobs) >= self.config.harbor.concurrency:
                break
            if closed:
                write_json(outbox(self.store, scene_id) / "reports" / path.name, {"target_reached": summary["target_reached"], "budget_exhausted": exhausted})
                handled.add(request_id)
                self._tell(scene_id, "report", f"Request `{path.stem}` was not evaluated: {closed}.")
                continue
            jobs[request_id] = asyncio.create_task(self.submit_file(scene_id, path))
            self.store.data["actors"][scene_id]["nudges"] = 0  # check-ins count only unproductive idle turns
        for request_id, job in list(jobs.items()):
            if request_id.startswith(scene_id + "/") and job.done():
                self.record_job(request_id, job)
                handled.add(request_id)
                del jobs[request_id]

    async def _tend_authors(self, clients: dict[str, Paseo], summary: dict, exhausted: bool, jobs: dict) -> tuple[bool, bool]:
        """Deliver pending messages to idle authors and check in on idle ones with nothing pending.
        Returns whether any author is working and whether any waits for an operator decision in Paseo."""
        alive = waiting = False
        finishing = exhausted or summary["target_reached"] or self.infrastructure_failed
        for scene_id, client in list(clients.items()):
            if scene_id in self.retired or scene_id in self.failed_authors:
                continue
            actor = self.store.data["actors"][scene_id]
            try:
                state = await client.poll() if actor.get("session") else IDLE
            except asyncio.TimeoutError:
                # The author's Paseo did not answer in time; it is asked again next round.
                actor["slow_rounds"] = actor.get("slow_rounds", 0) + 1
                if actor["slow_rounds"] >= SLOW_ROUNDS:
                    raise
                print(f"Author {scene_id} answered too slowly ({actor['slow_rounds']}/{SLOW_ROUNDS}); trying again.", file=sys.stderr)
                alive = True
                continue
            actor.pop("slow_rounds", None)
            if state["pending_permissions"]:
                # Only this author waits for the operator; the rest of production carries on.
                actor["waiting_permission"] = True
                waiting = True
                continue
            actor.pop("waiting_permission", None)
            if observe(actor, state) == "running":
                alive = True
                if self.config.paseo.timeout_s is not None and time.time() - actor.get("started_at", time.time()) > self.config.paseo.timeout_s:
                    await client.stop()
                continue
            thread = Thread(self.store.root, scene_id)
            evaluating = any(request_id.startswith(scene_id + "/") for request_id in jobs)
            if not finishing and not evaluating and self._scene_closed(scene_id):
                # This scene has what it needs: its author is released without another paid turn.
                if not thread.has("done", actor.get("epoch", 1)):
                    self._tell(scene_id, "done", "This scene reached its target. No further submissions will be evaluated.")
                await self._retire(scene_id, client)
                self.store.save()
                continue
            if (not finishing and not evaluating
                    and sum(s not in self.retired for s in clients) > self.config.paseo.max_authors):
                # Lowering the limit never cancels a paid turn. An idle excess author gives up its
                # place before receiving another message; pending messages stay in its thread.
                if await self._retire(scene_id, client):
                    alive = True
                else:
                    self.infrastructure_failed = True
                    return alive, waiting  # cannot enforce the lower limit: pause before buying another turn
                continue
            if not finishing and self._declared(scene_id) is None:
                # A turn a failed model call ended is resumed; it is not idleness to check in on. An
                # author that declared itself done or blocked on the operator is left as it is.
                if resume_after_failure(thread, self.store.root, scene_id, actor) == "exhausted":
                    self.failed_authors.add(scene_id)
                    actor["model_error_exhausted"] = True
                    print(f"Author {scene_id}: model service retries exhausted; continue the run to retry.", file=sys.stderr)
                    await self._retire(scene_id, client)
                    self.store.save()
                    continue
            if (not finishing and not evaluating and not thread.pending() and self._declared(scene_id) is None
                    and actor.get("nudges", 0) < self.config.budget.author_nudges):
                actual, expected = self._scene_progress(scene_id)
                self._tell(scene_id, "nudge", f"You are idle with no evaluation pending. This scene has {actual} of its "
                           f"{expected} qualifying trajectories. Revise rejected tasks or create new ones; "
                           "if this scene needs nothing more, declare it done.")
                actor["nudges"] = actor.get("nudges", 0) + 1
            try:
                if await deliver(thread, client, actor, outbox(self.store, scene_id), self._footer(scene_id, summary), self.redact):
                    alive = True
            except asyncio.TimeoutError:
                # Whether the message arrived is unknown: it counts as sent and is never sent twice.
                alive = True
            self.store.save()
        return alive, waiting

    def _close_threads(self, reason: str) -> None:
        """Record that production finished in every author thread. It is delivered if the run is
        continued later; no extra paid turn is started now."""
        for scene_id, actor in self.store.data["actors"].items():
            if scene_id != "analysis" and not Thread(self.store.root, scene_id).has("done", actor.get("epoch", 1)):
                self._tell(scene_id, "done", f"Production finished: {reason}. No further submissions will be evaluated. "
                           "Record any final lessons with trajevo-notes, then end your turn.")

    async def rewind(self, scene_id: str, reset_workspace: bool = False) -> None:
        """Replace one scene's author session; its notes, workspace and all evidence are kept."""
        if scene_id not in {scene["id"] for scene in self.store.data["scenes"]}:
            raise ConfigError(f"unknown scene: {scene_id}")
        actor = self.store.data["actors"].get(scene_id)
        if actor is None:
            raise ConfigError(f"scene {scene_id} has not started; there is nothing to rewind")
        if (actor.get("session") or actor.get("pending_start")) and await self.deployment.author_running(scene_id):
            await Paseo(self.store, self.config, scene_id).stop()
        archive = self.store.root / "private/archive" / f"{scene_id}-epoch{actor.get('epoch', 1)}-{time.time_ns()}"
        archive.mkdir(parents=True)
        status = self.store.root / "work" / scene_id / ".trajevo/status.json"
        if status.exists() or status.is_symlink():
            status.rename(archive / "status.json")
        if reset_workspace:
            await self.deployment.remove_author(scene_id)  # the container mounts the workspace being moved
            shutil.move(self.store.root / "work" / scene_id, archive / "work")
            actor.pop("handoff_complete", None)
        if actor.get("session"):
            actor.setdefault("previous_sessions", []).append(actor["session"])
        for name in ("session", "pending_start", "turn", "declared"):
            actor.pop(name, None)
        actor.update(epoch=actor.get("epoch", 1) + 1, nudges=0)
        self.store.save()

    async def produce(self) -> dict:
        started = time.monotonic()
        previous_elapsed = self.store.data.get("elapsed_s", 0)
        clients, jobs = {}, {}
        handled = {key for key, report in self.store.data.get("requests", {}).items()
                   if not (report.get("retryable") and self.harbor.retry_failed)}
        try:
            await self.deployment.gateway()
            if not await prepare(self.store, self.config, self.deployment):
                return export_run(self.store, self.config)
            await self.harbor.preflight()
            summary = self.summary = export_run(self.store, self.config)
            if summary["target_reached"]:
                self.store.data["status"] = "completed"
                return summary
            if self._time_up(previous_elapsed + time.monotonic() - started):
                self.store.data["status"] = "budget_exhausted"
                return summary
            await self._fill_slots(clients, jobs)
            self.store.data["status"] = "producing"
            self.store.save()
            try:
                while True:
                    elapsed = previous_elapsed + time.monotonic() - started
                    self.store.data["elapsed_s"] = elapsed
                    summary = self.summary = read_json(self.store.root / "export/summary.json")
                    stopped = (self.store.root / "private/stop").exists()
                    exhausted = self._exhausted(elapsed, stopped)
                    closed = ("the production target was reached" if summary["target_reached"] else
                              "production was stopped" if stopped else
                              "the time budget was used up" if self._time_up(elapsed) else None)
                    for scene_id in clients:
                        self._queue(scene_id, jobs, handled, summary, closed=closed, exhausted=exhausted)
                        self.store.save()
                    summary = self.summary = read_json(self.store.root / "export/summary.json")
                    exhausted = self._exhausted(elapsed, stopped)
                    if (summary["target_reached"] or exhausted) and not jobs:
                        self.store.data["status"] = "stopped" if stopped else ("completed" if summary["target_reached"] else (
                            "infrastructure_error" if self.infrastructure_failed else "budget_exhausted"))
                        if self.store.data["status"] in ("completed", "budget_exhausted"):
                            self._close_threads("the target was reached" if summary["target_reached"] else "the budget was used up")
                        break
                    if not jobs and self.infrastructure_failed:
                        self.store.data["status"] = "infrastructure_error"
                        break
                    alive, waiting = await self._tend_authors(clients, summary, exhausted, jobs)
                    if not (exhausted or summary["target_reached"] or self.infrastructure_failed):
                        alive = await self._fill_slots(clients, jobs) or alive
                    if not alive and not jobs:
                        # Nothing else can progress: hand back to the operator.
                        self.store.data["status"] = "waiting_permission" if waiting else (
                            "infrastructure_error" if self.infrastructure_failed or self.failed_authors else "incomplete")
                        break
                    await asyncio.sleep(self.config.paseo.poll_s)
            finally:
                # Do not discard pending paid trials when stopping an author session.
                if jobs:
                    print(f"Waiting for {len(jobs)} running evaluation(s) to finish; press Ctrl+C again to leave "
                          "them running in the background.", file=sys.stderr)
                    await asyncio.gather(*jobs.values(), return_exceptions=True)
                    for request_id, job in jobs.items():
                        self.record_job(request_id, job)
                for scene_id, client in clients.items():
                    if scene_id in self.retired:
                        continue  # its container is stopped already
                    try:
                        await client.stop()
                    except Exception as exc:  # production's own outcome stands
                        print(f"Could not stop an author session: {exc}", file=sys.stderr)
        except BaseException:
            self.store.data["status"] = "interrupted"
            raise
        finally:
            self.store.data["elapsed_s"] = previous_elapsed + time.monotonic() - started
            self.store.save()
        return export_run(self.store, self.config)
