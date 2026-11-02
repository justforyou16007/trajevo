"""Production policy over Paseo sessions and native Harbor jobs."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
import re
import time

from trajevo.config import Config
from trajevo.deployment import ASSETS, Deployment
from trajevo.export import export_run, private_values, trajectory
from trajevo.fsutil import read_json, write_json
from trajevo.harbor import Harbor, validate_task
from trajevo.leakage import check_task
from trajevo.paseo import Paseo
from trajevo.prepare import handoff_author, prepare, reference_index
from trajevo.state import Store
from trajevo.targets import scenario_targets


class Pipeline:
    def __init__(self, store: Store, config: Config):
        self.store, self.config = store, config
        self.deployment = Deployment(store, config)
        self.harbor = Harbor(store, config, self.deployment)
        self.limit = asyncio.Semaphore(config.harbor.concurrency)
        self.revisions: dict[str, asyncio.Lock] = {}
        self.attempted: set[str] = set()
        self.infrastructure_failed = False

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
        write_json(self.store.root / "work" / scene / ".trajevo/reports" / (name + ".json"), report)
        self.store.data.setdefault("requests", {})[request_id] = report
        self.infrastructure_failed |= bool(report.get("retryable"))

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
            validate_task(snapshot, self.config)
            for file in snapshot.rglob("*"):
                if file.is_file() and any(secret.encode() in file.read_bytes() for secret in private_values(self.store, self.config) if secret):
                    raise ValueError("submitted task contains an execution credential")
            persona = mode["persona"]
            if persona and (not (snapshot / persona).resolve().is_relative_to(snapshot.resolve()) or not (snapshot / persona).is_file()):
                raise ValueError("persona must be a file within the submitted task")
        except (ValueError, FileNotFoundError, NotADirectoryError, KeyError) as exc:
            return {"status": "invalid", "budget_counted": False, "retryable": False,
                    "error": self.redact(str(exc)), "accepted": False}
        async with self.revisions.setdefault(key, asyncio.Lock()):
            return await self.evaluate_submission(scene, key, snapshot, mode)

    async def evaluate_submission(self, scene: str, key: str, snapshot: Path, mode: dict) -> dict:
        async with self.limit:
            progress = export_run(self.store, self.config)
            submission = self.store.data["submissions"].get(key)
            # Return durable evidence before checking limits. A duplicate never buys work.
            cached_result = submission and submission.get("status") in ("accepted", "rejected", "infrastructure_error")
            retry = submission and submission.get("status") == "infrastructure_error" and self.harbor.retry_failed and key not in self.attempted
            if not cached_result or retry:
                if progress["target_reached"]:
                    return {"target_reached": True, "remaining_trajectories": 0}
                if self.store.used_submissions() >= self.config.budget.submissions and not (submission and submission.get("status") == "evaluating"):
                    return {"budget_exhausted": True}
            if not submission:
                submission = {"scene": scene, "snapshot": str(snapshot), "mode": mode}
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
                                segments, problems = trajectory(attempt, self.config, private_values(self.store, self.config))
                                attempt["trajectory_problems"] = problems or ([] if segments else ["no trainable context"])
                        evaluation["accepted"] = evaluation["accepted"] and any(
                            a["passed"] and not a.get("trajectory_problems") for a in evaluation["attempts"])
                        submission["evaluation"] = evaluation
                        ungraded = any(not a.get("graded") for a in
                            [evaluation["oracle"], evaluation["nop"], *evaluation["attempts"]])
                        submission["status"] = "accepted" if evaluation["accepted"] else ("infrastructure_error" if ungraded else "rejected")
                    else:
                        submission["status"] = "rejected"
                except Exception as exc:
                    submission.update(status="infrastructure_error", error=self.redact(f"{type(exc).__name__}: {exc}"), diagnostics=self.diagnostics(exc))
                finally:
                    self.store.save()
            summary = export_run(self.store, self.config)
            return {"task": key, "check": submission.get("check"), "evaluation": self.public_evaluation(submission.get("evaluation", {})),
                    "status": submission["status"], "budget_counted": submission["status"] != "infrastructure_error",
                    "retryable": submission["status"] == "infrastructure_error",
                    **{k: submission[k] for k in ("error", "diagnostics") if k in submission},
                    "target_reached": summary["target_reached"], "remaining_trajectories": summary["remaining_trajectories"]}

    def redact(self, text: str) -> str:
        for secret in private_values(self.store, self.config):
            text = text.replace(secret, "[redacted]")
        return text

    def public_evaluation(self, evaluation: dict) -> dict:
        result = {}
        for name in ("oracle", "nop"):
            if name in evaluation:
                result[name] = self.public_attempt(evaluation[name])
        result["attempts"] = [self.public_attempt(a) for a in evaluation.get("attempts", [])]
        return {**result, "accepted": evaluation.get("accepted", False), "pass_rate": evaluation.get("pass_rate")}

    def public_attempt(self, attempt: dict) -> dict:
        result = {k: v for k, v in attempt.items() if k not in ("job", "trial", "log")}
        if attempt.get("trial"):
            file = Path(attempt["trial"]) / "verifier/test-stdout.txt"
            if file.exists():
                text = file.read_text(encoding="utf-8", errors="replace")[-5000:]
                for secret in private_values(self.store, self.config):
                    text = text.replace(secret, "[redacted]")
                result["verifier_feedback"] = text
        return result

    def diagnostics(self, exc: Exception) -> str:
        text = "\n".join(getattr(exc, "__notes__", []))
        for secret in private_values(self.store, self.config):
            text = text.replace(secret, "[redacted]")
        return text[-4000:]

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
            summary = export_run(self.store, self.config)
            if summary["target_reached"]:
                self.store.data["status"] = "completed"
                return summary
            if self.config.budget.seconds is not None and previous_elapsed + time.monotonic() - started >= self.config.budget.seconds:
                self.store.data["status"] = "budget_exhausted"
                return summary
            scenes = self.store.data["scenes"]
            expectations = scenario_targets([s["id"] for s in scenes], self.store.data["target"],
                                            {s["id"]: s.get("expected_trajectories") for s in scenes})
            async with AsyncExitStack() as stack:
                prompt = (ASSETS / "author.md").read_text(encoding="utf-8")
                for scene in scenes:
                    actor = await self.deployment.author(scene["id"], "author")
                    handoff_author(self.store, self.config, scene, actor)
                    write_json(Path(actor["workspace"]) / "request.json", {"scene": scene, "feedback": "feedback.md",
                        "target_trajectories": expectations[scene["id"]],
                        "global_target": self.store.data["target"], "approved_images": self.config.harbor.approved_images,
                        "judge_model": self.config.role("judge").model, "harbor_version": self.config.harbor.version})
                    client = await stack.enter_async_context(Paseo(self.store, self.config, scene["id"]))
                    clients[scene["id"]] = client
                    summary = export_run(self.store, self.config)
                    if summary["target_reached"]:
                        break
                    state = (await client.poll()).get("state", {}) if actor.get("session") else {}
                    if state.get("status") != "running":
                        if actor.get("turns", 0) >= self.config.budget.author_sessions:
                            continue
                        await client.start(prompt)
                        actor["turns"] = actor.get("turns", 0) + 1
                    print(f"Author {scene['id']}: {actor['url']}", flush=True)
                self.store.data["status"] = "producing"
                self.store.save()
                try:
                    while True:
                        elapsed = previous_elapsed + time.monotonic() - started
                        self.store.data["elapsed_s"] = elapsed
                        summary = read_json(self.store.root / "export/summary.json")
                        exhausted = (self.config.budget.seconds is not None and elapsed >= self.config.budget.seconds) or self.store.used_submissions() >= self.config.budget.submissions
                        stopped = (self.store.root / "private/stop").exists()
                        exhausted = exhausted or stopped
                        for scene_id, client in clients.items():
                            work = self.store.root / "work" / scene_id
                            for directory in (work / ".trajevo", work / ".trajevo/requests", work / ".trajevo/reports"):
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
                                if len(jobs) >= self.config.harbor.concurrency:
                                    break
                                timed_out = self.config.budget.seconds is not None and elapsed >= self.config.budget.seconds
                                if summary["target_reached"] or stopped or timed_out:
                                    write_json(work / ".trajevo/reports" / path.name, {"target_reached": summary["target_reached"], "budget_exhausted": exhausted})
                                    handled.add(request_id)
                                    continue
                                jobs[request_id] = asyncio.create_task(self.submit_file(scene_id, path))
                            for request_id, job in list(jobs.items()):
                                if not request_id.startswith(scene_id + "/") or not job.done():
                                    continue
                                self.record_job(request_id, job)
                                handled.add(request_id)
                                del jobs[request_id]
                            self.store.save()
                        summary = read_json(self.store.root / "export/summary.json")
                        exhausted = stopped or (self.config.budget.seconds is not None and elapsed >= self.config.budget.seconds) or self.store.used_submissions() >= self.config.budget.submissions
                        if (summary["target_reached"] or exhausted) and not jobs:
                            self.store.data["status"] = "stopped" if stopped else ("completed" if summary["target_reached"] else (
                                "infrastructure_error" if self.infrastructure_failed else "budget_exhausted"))
                            break
                        if not jobs and self.infrastructure_failed:
                            self.store.data["status"] = "infrastructure_error"
                            break
                        alive = False
                        for scene_id, client in clients.items():
                            report = await client.poll()
                            state = report.get("state") or {}
                            actor = self.store.data["actors"][scene_id]
                            if state.get("pendingPermissions"):
                                self.store.data["status"] = "waiting_permission"
                                break
                            if state.get("status") == "running":
                                alive = True
                                if self.config.paseo.timeout_s is not None and time.time() - actor.get("started_at", time.time()) > self.config.paseo.timeout_s:
                                    await client.stop()
                            elif not exhausted and not self.infrastructure_failed and not summary["target_reached"] and actor["turns"] < self.config.budget.author_sessions:
                                await client.start(f"Continue the scenario. {summary['remaining_trajectories']} qualifying trajectories remain globally. Read host reports, revise failed tasks or create new ones. Use installed skills and finish within the remaining budget.")
                                actor["turns"] += 1
                                alive = True
                        if self.store.data["status"] == "waiting_permission" or (not alive and not jobs):
                            if self.store.data["status"] != "waiting_permission":
                                self.store.data["status"] = "incomplete"
                            break
                        await asyncio.sleep(self.config.paseo.poll_s)
                finally:
                    # Do not discard pending paid trials when stopping an author session.
                    if jobs:
                        await asyncio.gather(*jobs.values(), return_exceptions=True)
                        for request_id, job in jobs.items():
                            self.record_job(request_id, job)
                    for client in clients.values():
                        await client.stop()
        except BaseException:
            self.store.data["status"] = "interrupted"
            raise
        finally:
            self.store.data["elapsed_s"] = previous_elapsed + time.monotonic() - started
            self.store.save()
            if self.store.data["status"] == "stopped":
                from trajevo.deployment import stop
                await stop(self.store)
        return export_run(self.store, self.config)
