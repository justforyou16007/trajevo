"""`trajevo submit`: the one boundary between producing a task and counting it.

A producer (or the desk) hands in a task directory. The host freezes it, refuses copies of the
original tasks, has the judge review it, runs the reference, doing nothing and the solver, and
returns the whole report at once. Everything it buys is kept by stage, so handing in the same task
again returns the earlier verdict and an interrupted evaluation continues where it stopped; every
verdict also goes into the run's ledger.

Both tracks: a directory with `task.toml` is a Harbor task, one with `task.json` a harness task on
the producer's environment (`environment/` next to `tasks/` unless given)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from filelock import FileLock

from trajevo.agents.deployment import Deployment
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json, remove_tree, write_json, write_text
from trajevo.core.process import detached_process, hidden_process, host_env, live_processes, process_alive, process_created
from trajevo.core.secrets import credentials, redact, run_secrets
from trajevo.core.slots import slot
from trajevo.core.state import SUBMISSION_FINAL as FINAL, Store, tree_digest
from trajevo.data.export import make_record, record_path
from trajevo.data.trajectory import TRAINABLE_KINDS, build_segments, load, render_transcript
from trajevo.evaluation.harbor import Harbor, validate_task
from trajevo.evaluation.leakage import LeakageIndex, check_harness_task, check_material, check_task
from trajevo.harness.package import check_tools, load_environment, load_task
from trajevo.harness.trial import Trials
from trajevo.production import assignments, ledger, references
from trajevo.production.kernel import imported
from trajevo.production.review import review, skipped

BACKOFF_S = 30
TRANSCRIPT_HEAD, TRANSCRIPT_TAIL = 20_000, 180_000


def track_of(task: Path) -> str:
    if (task / "task.toml").is_file():
        return "harbor"
    if (task / "task.json").is_file():
        return "harness"
    raise ConfigError(f"{task} is neither a Harbor task (task.toml) nor a harness task (task.json)")


def slug(task: Path) -> str:
    return re.sub(r"[^a-z0-9_-]", "-", task.name.lower()).strip("-") or "task"


class Submission:
    def __init__(self, store: Store, config: Config):
        self.store, self.config = store, config
        self.deployment = Deployment(store, config)
        self.trials = Trials(store, config, self.deployment)
        self.harbor = Harbor(store, config, self.deployment)
        self.harbor.retry_failed = True  # handing a task in again is the go-ahead to retry what was left unscored
        # Several submissions can evaluate in one process (batch import): the gateway lock below is
        # a blocking file lock held across awaits, so serialize those calls first or an event loop
        # would deadlock on the second coroutine.
        self._gateway_lock = asyncio.Lock()

    def redact(self, text: str) -> str:
        return redact(self.store.root, text, self.config)

    async def submit(self, direction: str, task: Path, environment: Path | None = None, assignment: str | None = None) -> dict:
        """Hand a task in and evaluate it in this process."""
        key, meta, prepared = await self.hand_in(direction, task, environment, assignment)
        return await self.run(key, meta, prepared)

    async def hand_in(self, direction: str, task: Path, environment: Path | None = None,
                      assignment: str | None = None, reused: str | None = None) -> tuple[str, dict, dict]:
        """Freeze a task (and its environment) and check its format; nothing is bought. What is
        wrong here is the producer's to fix and is reported at once. Evaluation reads only the
        frozen copies, so what is judged is what was stored under the revision. `reused` names the
        library task a reused one is a copy of (`reuse`)."""
        self.store.direction(direction)
        task = task.resolve()
        if not task.is_dir():
            raise ConfigError(f"{task} is not a task directory")
        self.own_name(direction, task.name, assignment)
        track = track_of(task)
        if self.config.mode == "rl" and track != "harbor":
            raise ConfigError("this run makes RL data: it takes Harbor tasks only (a task.toml, the harbor-task skill)")
        references.index(self.store, self.config)  # declared and unchanged; refuses before anything else
        sources = [task]
        if track == "harness":
            if (self.store.assignments().get(assignment or "") or {}).get("kind") in ("derive", "adopt", "salvage"):
                environment = None  # its world is its parent's, salvaged revision's, or seed's, whatever is named
            environment = (environment or assignments.environment_for(self.store, assignment, direction, task)).resolve()
            if not (environment / "environment.json").is_file():
                raise ConfigError(f"{environment} is not an environment (no environment.json)")
            sources.append(environment)
        secrets = credentials(run_secrets(self.store.root, self.config))
        for root in sources:
            for path in root.rglob("*"):
                if path.is_file() and secrets.found_bytes(path.read_bytes()):
                    raise ConfigError(f"{path.name} contains an execution credential")
        digest = self.store.environment(environment)[0] if track == "harness" else ""
        key, _ = self.store.snapshot(task, direction, slug(task), digest)
        made_by = self.store.assignments().get(assignment or "") or {}
        benchmark = imported(task)
        meta = {"direction": direction, "task": task.name, "track": track, "environment": digest or None,
                **({"imported": benchmark} if benchmark else {}),
                **({"assignment": assignment} if assignment else {}), **({"reused": reused} if reused else {}),
                # A seed handed in again: a parent here, not counted and not exported.
                **({"seed": made_by["seed"]} if made_by.get("kind") == "adopt" else {})}
        write_json(self.store.layout.evaluations / key / "handed.json", meta)
        prepared = await self.prepare(key, meta)  # a revision refused here is the producer's to fix, not counted
        if assignment:
            assignments.reserve_revision(self.store, assignment, key,
                                         assignments.revision_limit(self.store.assignments().get(assignment) or {}, self.config))
        return key, meta, prepared

    def own_name(self, direction: str, name: str, assignment: str | None) -> None:
        """A task's name in its direction belongs to the assignment that first handed it in, so a
        revision never replaces another assignment's accepted task. The name is reserved here,
        before anything is frozen or bought; the desk (no assignment) may hand in any name."""
        path = self.store.layout.private / "names" / direction / f"{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.store.layout.lock(f"name-{direction}-{name}")), timeout=60):
            if path.is_file():
                owner = read_json(path).get("assignment")
                salvaging = (self.store.assignments().get(assignment or "") or {}).get("salvage_from")
                if assignment is not None and owner != assignment and (salvaging is None or owner != salvaging):
                    raise ConfigError(f"the task name {name} belongs to {'assignment ' + owner if owner else 'the desk'}; "
                                      "give your task a name of its own")
                if assignment is not None and salvaging and owner == salvaging:
                    write_json(path, {"assignment": assignment, "salvaged_from": owner, "at": time.time()})
            else:
                write_json(path, {"assignment": assignment, "at": time.time()})

    async def prepare(self, key: str, meta: dict) -> dict:
        """What evaluating a frozen revision needs, read from the frozen copies."""
        frozen = self.store.layout.tasks / key
        if meta["track"] == "harness":
            environment = self.store.layout.environments / meta["environment"][:16]
            data = load_environment(environment)
            settings = load_task(frozen, environment, data, self.config)
            await self.gateway()
            tools = await self.trials.tools(environment, data)
            check_tools(frozen, settings, tools)
            return {"environment_dir": environment, "environment": data, "settings": settings, "tools": tools}
        if problems := await self.harbor.lint(frozen):
            raise ConfigError("harbor lint: " + "; ".join(problems))
        validate_task(frozen, self.config, {item["tag"] for item in assignments.bases(self.store)},
                      reference=not imported(frozen))
        await assignments.ensure_bases(self.store, frozen)
        return {}

    async def resume(self, key: str) -> dict:
        """Evaluate a revision handed in earlier (`trajevo evaluate`, in a process of its own)."""
        meta = read_json(self.store.layout.evaluations / key / "handed.json")
        return await self.run(key, meta, await self.prepare(key, meta))

    def finished(self, key: str) -> dict | None:
        """The report of a revision already judged, its verdict checked against the ledger."""
        item = self.store.submission(key)
        if not item or item.get("status") not in FINAL:
            return None
        ledger.ensure(self.store, key, "submission", self.store.layout.submissions / f"{key}.json")
        return self.report(key, item)

    async def run(self, key: str, meta: dict, prepared: dict) -> dict:
        with self.store.submission_lock(key):
            if report := self.finished(key):
                return report
            item = self.store.submission(key)
            if item is None:
                limit = self.config.budget.evaluations
                if limit is not None and self.store.evaluated() >= limit:
                    raise ConfigError(f"this run evaluated its {limit} submissions (budget.evaluations)")
                item = {"key": key, **meta, "submitted_at": time.time()}
            item.update(status="evaluating", started_at=time.time(), pid=os.getpid(), created=process_created(os.getpid()))
            item.pop("error", None)
            self.store.save_submission(key, item)
            try:
                item.update(await self.evaluate(key, self.store.layout.tasks / key, meta["track"], prepared, meta))
            except Exception as exc:
                item.update(status="unscored", error=self.redact(f"{type(exc).__name__}: {exc}"))
            item["finished_at"] = time.time()
            for field in ("pid", "created"):
                item.pop(field, None)
            # Acceptances are published one at a time, each checked again against the accepted tasks
            # as they are now: two assignments evaluating the same request at once cannot both count.
            with FileLock(str(self.store.layout.lock("accept")), timeout=300):
                if item["status"] == "accepted" and not meta.get("imported"):
                    again = siblings(self.store, self.config, self.store.layout.tasks / key, meta)
                    if not again["passed"]:
                        item.update(status="rejected", siblings=again)
                self.store.save_submission(key, item)
                if item["status"] in FINAL:
                    ledger.record(self.store, key, "submission", self.store.layout.submissions / f"{key}.json")
            return self.report(key, item)

    async def evaluate(self, key: str, task: Path, track: str, prepared: dict, meta: dict | None = None) -> dict:
        await self.gateway()
        index = references.index(self.store, self.config)
        if track == "harness":
            check = check_harness_task(task, prepared["environment_dir"], index, self.config.leakage)
        else:
            # An imported problem shows the agent the reference `Model`, the public cases (all
            # prepared rows when `private_case_ratio=0.0` so the agent sees the real input
            # contract without guessing), and the AST degradation check, while `tests/task/` holds
            # the full public + (ratio-split) private suite (`prepared_cases.json`). Public rows
            # overlap with `tests/task/`, so `tests/task` and `tests/eval/validate_ascendc_impl.py`
            # are declared public_paths.
            public = ("tests/task", "tests/eval/validate_ascendc_impl.py") if (meta or {}).get("imported") else ()
            check = check_task(task, index, self.config.leakage, public_paths=public)
            # The base images it builds on are what its agent sees too, whoever made them.
            from trajevo.production.library import run_bases
            more = [reason for record in run_bases(self.store, task)
                    for reason in check_material(self.store.layout.bases / record["digest"][:12], f"base image {record['tag']}",
                                                 index, self.config.leakage)]
            if more:
                check = {**check, "passed": False, "reasons": [*check["reasons"], *more]}
        result: dict = {"check": check}
        if not check["passed"]:
            return {**result, "status": "rejected"}
        # Problems of one benchmark resemble each other by construction, so the check that refuses
        # an assignment for repeating another's request would refuse the benchmark after its first.
        if not (meta or {}).get("imported"):
            result["siblings"] = siblings(self.store, self.config, task, meta or self.store.submission(key) or {})
            if not result["siblings"]["passed"]:
                return {**result, "status": "rejected"}
        settings, tools = prepared.get("settings") or {}, prepared.get("tools")
        derived = (self.store.assignments().get((meta or {}).get("assignment") or "") or {}).get("kind") in ("derive", "salvage")
        required = self.config.review.required_derived if derived else self.config.review.required
        verdict = (await self.retrying(lambda: review(self.store, self.config, self.deployment, key, task, track, tools,
                                                      settings or None, required))
                   if self.config.review.enabled else skipped())
        result["review"] = verdict
        if not verdict.get("graded"):
            return {**result, "status": "unscored"}
        if not verdict["passed"]:
            return {**result, "status": "rejected"}
        stage, solver_mode = self.stages(key, task, track, prepared)
        attempts_wanted = self.config.harness.attempts if track == "harness" else self.config.harbor.attempts
        # An imported problem has no reference solution: nobody holds a correct kernel for a
        # thousand operators, and getting them is what the run is for. What is left still has to
        # hold — doing nothing must fail — and that is what proves the judging is not giving marks
        # away. A task whose reference cannot be run is not a task whose verifier is unchecked.
        stages = []
        if (meta or {}).get("imported"):
            result["oracle"] = {"graded": True, "passed": True, "skipped": "imported problem: no reference solution"}
        else:
            result["oracle"] = await self.retrying(stage("oracle", "replay"))
            stages.append(result["oracle"])
        if result["oracle"]["graded"] and result["oracle"]["passed"]:  # nothing else is bought for a failed reference
            result["nop"] = await self.retrying(stage("nop", "nop"))
            stages.append(result["nop"])
        nop = result.get("nop") or {}
        references_pass = result["oracle"]["graded"] and result["oracle"]["passed"] and nop.get("graded") and not nop.get("passed")
        attempts = await self.tries(key, track, stage, solver_mode, attempts_wanted) if references_pass else []
        result["attempts"] = attempts
        if settings.get("reasoning_effort"):
            result["reasoning_effort"] = settings["reasoning_effort"]  # what the task asked of the model's tries
        stages += attempts
        if any(not stage_.get("graded") for stage_ in stages):
            return {**result, "status": "unscored"}
        accepted = references_pass and any(a["passed"] and not a.get("trajectory_problems") for a in attempts)
        if accepted:
            result["difficulty"] = difficulty(attempts, self.config)
            if reason := uncounted(result["difficulty"], self.config):
                result["uncounted"] = reason
        # Archive delivered artifacts under `evidence/submissions/<key>/artifacts/` (preferring the
        # first passing attempt, else the first attempt with collected files) so deliverables are
        # directly visible under `submissions/` alongside `<key>.json`.
        chosen = next(
            (a for a in attempts if a.get("passed") and a.get("artifacts") and Path(a["artifacts"]).is_dir() and any(Path(a["artifacts"]).iterdir())),
            None,
        ) or next(
            (a for a in attempts if a.get("artifacts") and Path(a["artifacts"]).is_dir() and any(Path(a["artifacts"]).iterdir())),
            None,
        )
        if chosen is not None:
            src_art = Path(chosen["artifacts"])
            dst_art = self.store.layout.submissions / key / "artifacts"
            if dst_art.exists():
                remove_tree(dst_art)
            copy_tree(src_art, dst_art)
            files = sorted(p.relative_to(dst_art).as_posix() for p in dst_art.rglob("*") if p.is_file())
            result["artifacts"] = str(dst_art)
            result["collected_files"] = files
        return {**result, "status": "accepted" if accepted else "rejected"}

    def stages(self, key: str, task: Path, track: str, prepared: dict):
        """How a paid stage of this revision runs (`stage(name, mode)` gives the call), and the
        solver's mode."""
        settings = prepared.get("settings") or {}
        if track == "harness":
            def stage(name, mode):
                return lambda: self.trials.trial(key, name, task, prepared["environment_dir"], prepared["environment"], settings, mode)
            return stage, settings["mode"]

        def stage(name, mode):
            async def job():
                await self.harbor.preflight()
                # One queue for every Harbor job, whichever kind of environment it starts: what
                # they compete for is the same machines. Two limits, one per kind, would each be
                # satisfied while together asking for twice what there is.
                async with slot(self.store.layout.slots, "harbor",
                                lambda: self.store.load(self.config)["harbor"],
                                what=f"{key}-{name}", label=self.harbor.environment_kind()):
                    result = await self.harbor.job(key, task, name)
                saved = self.store.layout.evaluations / key / f"{name}.json"
                if result.get("graded") and saved.is_file():
                    ledger.ensure(self.store, key, name, saved)
                return result
            return job
        return stage, None

    async def tries(self, key: str, track: str, stage, mode, wanted: int) -> list[dict]:
        """The model's tries of a revision whose reference passed; independent, they run at once, as
        many as the run's trial places allow. Tries already judged are kept, not bought again."""
        attempts = list(await asyncio.gather(*(self.retrying(stage(f"solver-{index_ + 1:03}", mode)) for index_ in range(wanted))))
        secrets = credentials(run_secrets(self.store.root, self.config))
        for index_, attempt in enumerate(attempts):
            log = Path(attempt.get("log", ""))
            loaded = load(log) if attempt.get("graded") and log.is_file() else None  # read once for both
            if attempt.get("graded") and attempt.get("passed"):  # checked once, here: export trusts the record
                record, problems = make_record(attempt, self.config, secrets, loaded, track)
                attempt["trajectory_problems"] = problems
                if record is not None:
                    path = record_path(self.store, key, index_)
                    write_json(path, record)
                    # The verdict, in the ledger, names the record it lets the export use.
                    attempt["training_record_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
            attempt.update(self.transcript(key, index_, attempt, loaded, track))
        return attempts

    async def retrying(self, call, ok=lambda value: value.get("graded")) -> dict:
        """Run a paid stage again after a failing service, with a pause: a model or Docker failure
        says nothing about the task. A graded result, good or bad, is final."""
        result: dict = {"graded": False, "passed": False, "problem": "not run"}
        for attempt in range(self.config.budget.infrastructure_retries + 1):
            try:
                result = await call()
            except ConfigError:
                raise
            except Exception as exc:  # the service failed; tried again
                result = {"graded": False, "passed": False, "problem": self.redact(f"{type(exc).__name__}: {exc}")}
            if ok(result) or attempt == self.config.budget.infrastructure_retries:
                return result
            await asyncio.sleep(BACKOFF_S * 2 ** attempt)
        return result

    async def gateway(self) -> None:
        from filelock import FileLock
        async with self._gateway_lock:
            with FileLock(str(self.store.layout.lock("gateway")), timeout=300, is_singleton=True):
                await self.deployment.gateway()

    def transcript(self, key: str, index: int, attempt: dict, loaded=None, track: str = "harbor",
                   role: str = "solver") -> dict:
        """The solver's conversation as text next to its evidence, for the producer to read."""
        log = Path(attempt.get("log", ""))
        if not attempt.get("graded") or not log.is_file():
            return {}
        try:
            segments = build_segments(loaded if loaded is not None else log, self.config.export.compaction_markers,
                                      one_conversation=track == "harness")
            text = self.redact(render_transcript(segments))
        except Exception as exc:  # a malformed recording must not hide the verdict
            return {"transcript_error": self.redact(f"{type(exc).__name__}: {exc}")[-500:]}
        if len(text) > TRANSCRIPT_HEAD + TRANSCRIPT_TAIL:
            omitted = len(text) - TRANSCRIPT_HEAD - TRANSCRIPT_TAIL
            text = f"{text[:TRANSCRIPT_HEAD]}\n\n…[{omitted} characters omitted]…\n\n{text[-TRANSCRIPT_TAIL:]}"
        path = self.store.layout.evaluations / key / f"{role}-{index + 1:03}.md"
        write_text(path, text)
        replies = [message for segment in segments if segment.kind in TRAINABLE_KINDS
                   for message in segment.messages if message.get("role") == "assistant"]
        return {"transcript": str(path), "recorded_tool_calls": sum(len(message.get("tool_calls") or []) for message in replies),
                "reasoning_turns": sum(1 for message in replies if message.get("reasoning_content")),
                "assistant_turns": len(replies), "reasoning_chars": sum(len(message.get("reasoning_content") or "") for message in replies)}

    def report(self, key: str, item: dict) -> dict:
        progress = direction_progress(self.store, item["direction"])
        report = {**item, "progress": progress}
        report["text"] = self.redact(render(key, report))
        write_json(self.store.layout.evaluations / key / "report.json", report)
        return report


def evaluating(store: Store) -> list[str]:
    """Revisions a live process is evaluating now, including an evaluator still preparing; one
    whose process died is only waiting to be handed in again."""
    found = [key for key, item in store.submissions().items()
             if item.get("status") == "evaluating" and item.get("pid") and process_alive(item["pid"], item.get("created"))]
    for state in live_processes(store.layout.jobs):
        name = Path(state["pid_file"]).name
        if name.startswith("evaluate-") and (key := name[len("evaluate-"):-len(".pid.json")]) not in found:
            found.append(key)
    return found


def evaluator(store: Store, key: str) -> Path:
    return store.layout.jobs / f"evaluate-{key}.pid.json"


BREAKAWAY = """
import json, subprocess, sys
spec = json.loads(sys.argv[1])
with open(spec["log"], "ab", buffering=0) as out:
    child = subprocess.Popen(spec["argv"], cwd=spec["cwd"], stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, creationflags=spec["flags"])
print(child.pid)
"""


def spawn(store: Store, key: str, config_path: Path, project: Path) -> float:
    """Evaluate `key` in a process of its own (`trajevo evaluate`) that outlives the caller, so a
    producer's command ending or its session stopping never loses work already bought. Returns
    when it was started; an evaluator already at work on `key` is left to it."""
    return detached(store, evaluator(store, key), ["evaluate", store.root.name, key],
                    store.layout.job_logs / f"evaluate-{key}.log", config_path, project)


def job_alive(record: Path) -> bool:
    """Whether the process a job record names still runs."""
    state = read_json(record) if record.is_file() else {}
    return bool(state.get("running") and state.get("pid") and process_alive(state["pid"], state.get("created")))


def detached(store: Store, record: Path, command: list[str], log: Path, config_path: Path, project: Path) -> float:
    """Run a `trajevo` command in a process of its own that outlives the caller, its pid kept in
    `record`; returns when it was started. One already running under `record` is left to it."""
    record.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(record) + ".lock", timeout=60):
        state = read_json(record) if record.is_file() else {}
        if state.get("running") and state.get("pid") and process_alive(state["pid"], state.get("created")):
            return state.get("started_at", 0)
        argv = [sys.executable, "-u", "-m", "trajevo.cli", "--config", str(Path(config_path).resolve()),
                "--project", str(project), *command]
        log.parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        with log.open("ab", buffering=0) as stream:
            stream.write(f"\n--- {command[0]} {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        env = host_env({"PYTHONUNBUFFERED": "1"})
        if os.name == "nt":
            # Started through a launcher that exits at once, so the evaluator is no descendant of the
            # producer session whose command started it: ending that session's process tree spares it.
            spec = {"argv": argv, "cwd": store.data["cwd"], "log": str(log), "flags": detached_process()["creationflags"]}
            try:
                out = subprocess.run([sys.executable, "-c", BREAKAWAY, json.dumps(spec)], env=env, capture_output=True,
                                     text=True, timeout=60, **hidden_process())
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"could not start `{' '.join(command)}`: its launcher did not answer") from exc
            if out.returncode or not out.stdout.strip().isdigit():
                raise RuntimeError(f"could not start `{' '.join(command)}`: {out.stderr.strip()[-300:]}")
            pid = int(out.stdout.strip())
        else:
            with log.open("ab", buffering=0) as stream:
                pid = subprocess.Popen(argv, cwd=store.data["cwd"], env=env, stdin=subprocess.DEVNULL, stdout=stream,
                                       stderr=subprocess.STDOUT, **detached_process()).pid
        write_json(record, {"pid": pid, "created": process_created(pid), "running": True, "started_at": started})
        return started


def finish_evaluator(store: Store, key: str) -> None:
    finish_job(evaluator(store, key))


def finish_job(record: Path) -> None:
    with FileLock(str(record) + ".lock", timeout=60):
        if record.is_file():  # its pid may be a launcher's (a venv on Windows), not this process's
            write_json(record, {**read_json(record), "running": False})


async def wait(store: Store, key: str, since: float, poll_s: float = 3) -> dict:
    """The report of the evaluation of `key` started at `since`, once its process ends."""
    record = evaluator(store, key)
    while True:
        await asyncio.sleep(poll_s)
        state = read_json(record) if record.is_file() else {}
        if state.get("running") and state.get("pid") and process_alive(state["pid"], state.get("created")):
            continue
        item = store.submission(key) or {}
        report = store.layout.evaluations / key / "report.json"
        if item.get("status") not in (None, "evaluating") and item.get("finished_at", 0) >= since and report.is_file():
            return read_json(report)
        log = store.layout.job_logs / f"evaluate-{key}.log"
        tail = log.read_text(encoding="utf-8", errors="replace")[-1500:] if log.is_file() else ""
        return {"status": "unscored", "text": f"# revision `{key}`: the evaluation ended without a verdict\n{tail}\n"
                                              "Submit the same task again to continue; what was already judged is kept."}


def request_text(task: Path) -> str:
    """What a task asks for: its instruction, and the simulated user's goal."""
    return "\n".join((task / name).read_text(encoding="utf-8", errors="replace")
                     for name in ("instruction.md", "persona.md") if (task / name).is_file())


def solution_digest(task: Path) -> str | None:
    """What a task's reference does, as a digest: its tool calls (harness) or its solution files
    (Harbor). Names of keys and white space aside, two equal digests are the same work."""
    if (task / "solution.json").is_file():
        try:
            steps = json.loads((task / "solution.json").read_text(encoding="utf-8")).get("steps")
        except (OSError, ValueError, AttributeError):
            return None
        return hashlib.sha256(json.dumps(steps, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if steps else None
    if (task / "solution").is_dir():
        return tree_digest(task / "solution")
    return None


def siblings(store: Store, config: Config, task: Path, meta: dict) -> dict:
    """The run's other accepted tasks, and those earlier runs of the project accepted (the
    library's), so runs merged into one dataset never repeat each other: a request that mostly
    repeats one of them (in either direction of containment), or a reference solution that is one
    of theirs, adds nothing and is refused. Revisions of the same task do not count, nor a seed's
    or a reused task's own library copy."""
    from trajevo.production.library import earlier_tasks
    others = [(item["task"], store.layout.tasks / key) for (direction, name), (key, item) in ledger.accepted(store).items()
              if (direction, name) != (meta.get("direction"), meta.get("task"))]
    others += earlier_tasks(store, meta.get("seed") or meta.get("reused"))
    mine = solution_digest(task)
    same = [name for name, path in others if mine and solution_digest(path) == mine]
    if same:
        return {"passed": False, "closest": same[0], "score": 1.0,
                "reasons": [f"its reference solution is the accepted task {same[0]}'s: the work is the same; "
                            "make the task need different actions, not only different words"]}
    text = request_text(task)
    if not text.strip():
        return {"passed": True}
    docs = [(name, request_text(path)) for name, path in others]
    index = LeakageIndex.build([doc for doc in docs if doc[1].strip()], config.leakage.ngram)
    (covered, name), (repeated, other) = index.closest(text), index.nearest(text)
    score, closest = max((covered, name), (repeated, other), key=lambda pair: pair[0])
    limit = config.leakage.max_sibling_containment
    if score > limit:
        return {"passed": False, "closest": closest, "score": score,
                "reasons": [f"the request repeats the accepted task {closest} (overlap {score} > {limit}); make it ask for different work"]}
    return {"passed": True, "closest": closest, "score": score}


def difficulty(attempts: list[dict], config: Config) -> dict:
    """How hard an accepted task is for the run's model: its passes of its tries and pass rate, and
    how that compares with what the run's mode wants (`verdict`: too_easy, too_hard or fits; none
    when nothing is asked of it)."""
    passed = sum(bool(attempt.get("passed")) for attempt in attempts)
    rate = passed / len(attempts) if attempts else None
    verdict = None
    if rate is not None and config.mode == "rl":  # passing none or all of its tries, the model learns nothing from it
        low, high = config.difficulty.rl_pass_rates
        verdict = "too_easy" if rate > high or passed == len(attempts) else "too_hard" if rate < low or not passed else "fits"
    elif rate is not None and config.difficulty.max_pass_rate is not None:
        verdict = "too_easy" if rate > config.difficulty.max_pass_rate else "fits"
    return {"model": config.role("solver").model, "tries": len(attempts), "passed": passed, "pass_rate": rate, "verdict": verdict}


def uncounted(summary: dict, config: Config) -> str | None:
    """Why an accepted task does not count, by the model's pass rate: in RL mode outside
    `difficulty.rl_pass_rates` or at none or all of its tries, in SFT mode above
    `difficulty.max_pass_rate`."""
    passes = f"the model passed {summary['passed']} of {summary['tries']} tries"
    if config.mode == "rl":
        low, high = config.difficulty.rl_pass_rates
        if summary["verdict"] in ("too_easy", "too_hard"):
            if low <= summary["pass_rate"] <= high:  # the band holds it, but none or all of the tries passed
                return f"{passes}: it gives the model nothing to learn from"
            return f"{passes}, outside {low:.0%}-{high:.0%}"
        return None
    if summary["verdict"] == "too_easy":
        return f"{passes} (more than {config.difficulty.max_pass_rate:.0%})"
    return None


def direction_progress(store: Store, direction: str) -> dict:
    """The tasks this run made in a direction, counted as the supervisor counts them (seeds are not)."""
    accepted = len(assignments.made(store, assignments.pool(store).get(direction, [])))
    count = next((item.get("count") for item in store.directions() if item["id"] == direction), None)
    return {"accepted_tasks": accepted, "count": count}


def _stage_line(name: str, stage: dict | None) -> str:
    if not stage:
        return ""
    if not stage.get("graded"):
        return f"- {name}: not scored — {stage.get('problem') or (stage.get('exception') or {}).get('exception_type', '')}"
    outcome = "passed" if stage.get("passed") else f"failed (score {stage.get('score')})"
    extra = f" — {stage['problem']}" if stage.get("problem") else (f" — {stage['reason']}" if stage.get("reason") else "")
    counts = (f" · {stage['agent_tool_calls']} tool calls, {stage.get('user_turns', 0)} user turns"
              if stage.get("agent_tool_calls") is not None and name.startswith("solver") else "")
    return f"- {name}: {outcome}{counts}{extra}"


def ablation_lines(found: dict) -> list[str]:
    """What replaying the reference without each of its steps showed, as advice."""
    lines = [f"- without step {item['step']} (`{item['tool']}`) the reference leaves a different state, yet the verifier "
             "passes: check whether the verifier should require what that step does" for item in found.get("unrequired", [])]
    if found.get("unchecked"):
        lines.append(f"- the last {found['unchecked']} reference steps were not replayed without")
    if found.get("problem"):
        lines.append(f"- the reference could not be replayed without its steps: {found['problem']}")
    return lines


def render(key: str, report: dict) -> str:
    """The report a producer reads."""
    lines = [f"# {report['task']} ({report['track']}): {report['status']}", f"revision `{key}`"]
    if report.get("error"):
        lines.append(f"- error: {report['error']}")
    check = report.get("check") or {}
    if check and not check.get("passed"):
        lines.append("- copy check failed: " + "; ".join(check.get("reasons", [])))
    near = report.get("siblings") or {}
    if near and not near.get("passed"):
        lines.append("- repeats an accepted task (of this run or an earlier one): " + "; ".join(near.get("reasons", [])))
    verdict = report.get("review") or {}
    if verdict.get("graded") and not verdict.get("skipped"):
        lines.append("- review: " + ("passed" if verdict.get("passed") else "rejected"))
        lines += [f"  - {item['criterion']} (blocking): {item['explanation']}" for item in verdict.get("failed", [])]
        lines += [f"  - {item['criterion']} (feedback): {item['explanation']}" for item in verdict.get("feedback", [])]
    elif verdict and not verdict.get("graded"):
        lines.append(f"- review: not scored — {verdict.get('problem')}")
    for name in ("oracle", "nop"):
        line = _stage_line({"oracle": "reference", "nop": "doing nothing"}[name], report.get(name))
        if line:
            lines.append(line)
            trial = Path((report.get(name) or {}).get("trial") or "")
            output = trial / "verifier/test-stdout.txt"
            if name == "oracle" and not report[name].get("passed") and output.is_file():
                lines.append("  verifier output:\n  " + output.read_text(encoding="utf-8", errors="replace")[-1500:].replace("\n", "\n  "))
    for index, attempt in enumerate(report.get("attempts", [])):
        lines.append(_stage_line(f"solver {index + 1:03}", attempt))
        if attempt.get("trajectory_problems"):
            lines.append("  trajectory problems: " + ", ".join(attempt["trajectory_problems"]))
        if attempt.get("assistant_turns"):
            lines.append(f"  reasoning in {attempt.get('reasoning_turns', 0)}/{attempt['assistant_turns']} replies"
                         + (f", {attempt['reasoning_chars'] // attempt['assistant_turns']} characters a reply on average"
                            if attempt.get("reasoning_chars") is not None else ""))
        if attempt.get("transcript"):
            lines.append(f"  transcript: {attempt['transcript']}")
        output = Path(attempt.get("trial") or "") / "verifier/test-stdout.txt"
        if attempt.get("graded") and not attempt.get("passed") and output.is_file():
            lines.append("  verifier output:\n  " + output.read_text(encoding="utf-8", errors="replace")[-1500:].replace("\n", "\n  "))
    found = report.get("difficulty") or {}
    effort = report.get("reasoning_effort") or "the model's default"
    if found.get("pass_rate") is not None:
        lines.append(f"- the model ({found.get('model')}) passed {found['passed']} of {found['tries']} tries"
                     + (f", at reasoning effort {effort}" if report.get("track") == "harness" else ""))
    if report.get("uncounted") and found.get("verdict") == "too_hard":
        lines.append(f"- accepted, but it does not count: {report['uncounted']}. The model rarely solves it, so it gets "
                     "little signal from it. Make it easier where the failing transcripts show it went wrong (a shorter "
                     "chain, fewer distractors, a clearer request), without saying how to solve it, and submit it again "
                     "under the same name; a counted revision replaces this one.")
    elif report.get("uncounted"):
        lines.append(f"- accepted, but it does not count: {report['uncounted']}. The model can already do this work, so it "
                     "learns little from it. Make the task harder where the transcripts show the work came easy, and "
                     "submit it again under the same name; a counted revision replaces this one.")
    if report["status"] == "unscored":
        lines.append("Not scored because a service failed, not because of the task. Submit the same task again to continue; "
                     "what was already judged is kept.")
    progress = report.get("progress") or {}
    lines.append(f"Direction progress: {progress.get('accepted_tasks')} accepted of {progress.get('count')}")
    return "\n".join(line for line in lines if line)
