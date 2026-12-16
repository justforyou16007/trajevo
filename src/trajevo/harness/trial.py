"""Trials of the self-built harness: run a task in the run's evaluation container, judge the result
in a separate process there, and read the outcome in the shape Harbor attempts have, so the
submission, the report and the export treat both tracks alike. Model calls go through the run's
gateway like Harbor's.

Evidence is kept in stages: a trial whose run finished is never bought again, nor a verdict
already reached; only what is missing is done when a submission comes back for it."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import secrets
import time

from trajevo.agents.deployment import Deployment
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import file_digest, read_json, remove_tree, walk_tree, FILE, write_json, write_text
from trajevo.core.slots import slot
from trajevo.core.state import Store
from trajevo.data.gateway import wait_drained
from trajevo.harness.container import ContainerError, EvalContainer, pack, unpack
from trajevo.harness.package import load_solution
from trajevo.production import ledger

# How a trial ended without a verdict on the agent's work: the model service failed.
UNSCORED = ("model_error",)
# Failures of the services a verifier calls, rather than of the verifier's own code.
SERVICE_FAILURES = ("urllib.error", "HTTPError", "URLError", "TimeoutError", "ConnectionError", "socket.timeout",
                    "RemoteDisconnected", "JSONDecodeError")
CHECK_LIMITS = {"max_tool_calls": 1000, "max_user_turns": 30, "max_tool_result_chars": 20000, "max_context_tokens": 131072}
ABLATION_STEPS = 40  # reference steps replayed without, at most; a longer reference has the rest unchecked


def authored_failure(output: str) -> bool:
    """Whether a verifier crashed in the task's own code: a Python traceback that is not a failing
    judge or network call. Such a task is broken, which its producer fixes; it is not unscored."""
    return "Traceback (most recent call last)" in output and not any(marker in output for marker in SERVICE_FAILURES)


def clip(text: str, limit: int = 4000) -> str:
    return text if len(text) <= limit else text[-limit:]


def exported(directory: Path) -> dict[str, str]:
    """What a trial's environment exported, for comparing repeated runs."""
    return {relative: file_digest(path) for relative, path, kind in walk_tree(directory)
            if kind == FILE and relative != "result.json" and not relative.startswith(".initial/")}


class Trials:
    def __init__(self, store: Store, config: Config, deployment: Deployment):
        self.store, self.config, self.deployment = store, config, deployment
        self.container = EvalContainer(store, deployment)

    def model(self, role: str, log_id: str, extra: dict) -> tuple[dict, dict]:
        """The runner's model settings and, apart from them, the key that goes with them."""
        env = self.deployment.model_env(role, log_id, inside=True)
        protocol = self.config.harness.protocol
        name = f"TRAJEVO_{role.upper()}_KEY"
        return ({"protocol": protocol, "base_url": env["ANTHROPIC_BASE_URL" if protocol == "anthropic" else "OPENAI_BASE_URL"],
                 "model": self.config.role(role).model, "key_env": name, "extra": extra,
                 "max_output_tokens": self.config.harness.max_output_tokens},
                {name: env["ANTHROPIC_API_KEY"]})

    def limits(self, settings: dict) -> dict:
        harness = self.config.harness
        return {"max_tool_calls": settings.get("max_tool_calls", harness.max_tool_calls),
                "max_user_turns": settings.get("max_user_turns", harness.max_user_turns),
                "max_tool_result_chars": harness.max_tool_result_chars, "max_context_tokens": self.config.export.max_tokens}

    def spec(self, job: str, task: Path, mode: str, environment: dict, settings: dict, role: str = "solver") -> tuple[dict, dict]:
        """The runner's input: only what this mode needs, so no trial holds the solution or the tests
        unless it replays that solution."""
        seen: dict = {}
        if mode == "replay":
            seen["solution"] = load_solution(task)
        elif mode == "tool_calling":
            seen["instruction"] = (task / "instruction.md").read_text(encoding="utf-8")
        elif mode == "conversation":
            seen["persona"] = (task / "persona.md").read_text(encoding="utf-8")
        spec = {"mode": mode, "environment": environment, "task": seen, "system_prompt": settings.get("system_prompt") or "",
                "limits": self.limits(settings), "end_tools": settings.get("end_tools") or [], "agent_tools": settings.get("tools"),
                "skills": [{"name": skill["name"], "description": skill.get("description", ""), "path": skill["path"]}
                           for skill in settings.get("skills") or []]}
        keys: dict = {}
        harness = self.config.harness
        if mode in ("tool_calling", "conversation"):
            extra = (harness.reasoning_off if settings.get("reasoning") == "off"
                     else {**harness.reasoning_on, **harness.effort_fields(settings.get("reasoning_effort"))})
            spec["agent_model"], key = self.model(role, job, extra)
            keys.update(key)
        if mode == "conversation":
            spec["user_model"], key = self.model("user", job + "-user", harness.reasoning_off)
            keys.update(key)
        return spec, keys

    async def _run(self, label: str, spec: dict, keys: dict, environment_dir: Path, task: Path, out: Path) -> tuple[dict | None, str]:
        """One runner call in the container; the result and the runner's log."""
        payload = pack({"spec.json": json.dumps({**spec, "keys": keys}).encode("utf-8"), "env": environment_dir,
                        "seed": task / "seed"})
        archive, log = await self.container.call("trial", label, payload, timeout=self.config.harness.timeout_s)
        if out.exists():
            remove_tree(out)
        unpack(archive, out.parent)
        result = out / "result.json"
        return (read_json(result) if result.is_file() else None), log

    async def verify(self, directory: Path, task: Path, environment_dir: Path, label: str) -> dict:
        """Judge a finished trial apart from the agent: its output, the task's tests and the
        environment's shared helpers go to a process of their own."""
        judge = self.deployment.model_env("judge", f"{directory.parent.name}-{directory.name}-judge", inside=True)
        env = {"JUDGE_BASE_URL": judge["ANTHROPIC_BASE_URL"], "JUDGE_API_KEY": judge["ANTHROPIC_API_KEY"],
               "JUDGE_MODEL": self.config.role("judge").model}
        payload = pack({"out": directory / "out", "tests": task / "tests", "provided": environment_dir / "provided"})
        archive, _ = await self.container.call("verify", label + "-verify", payload, env, timeout=self.config.harness.timeout_s)
        verdict = directory / "verdict"
        if verdict.exists():
            remove_tree(verdict)
        unpack(archive, directory)
        output = (directory / "verifier.log").read_text(encoding="utf-8", errors="replace") if (directory / "verifier.log").is_file() else ""
        code = int((directory / "exit_code").read_text() or 1) if (directory / "exit_code").is_file() else 1
        write_text(directory / "verifier/test-stdout.txt", output)
        reward = directory / "verdict/reward.json"
        if code or not reward.is_file():
            if authored_failure(output):
                return {"graded": True, "passed": False, "score": 0.0,
                        "problem": f"tests/verify.py crashed instead of judging (exit {code}); fix the verifier: {clip(output, 1500)}"}
            return {"graded": False, "passed": False, "score": None, "problem": f"the verifier could not judge (exit {code}): {clip(output, 1500)}"}
        rewards = read_json(reward)
        strict = rewards.get("task_completed_correctly") if isinstance(rewards, dict) else None
        if strict not in (0, 1):
            return {"graded": True, "passed": False, "score": 0.0, "problem": "the verifier must write task_completed_correctly as 0 or 1"}
        details = directory / "verdict/details.json"
        return {"graded": True, "passed": strict == 1, "score": rewards.get("partial_credit", strict), "rewards": rewards,
                **({"reason": read_json(details).get("reason")} if details.is_file() else {})}

    def slot(self):
        return slot(self.store.layout.slots, "trial", lambda: self.store.load(self.config)["trials"])

    async def trial(self, key: str, name: str, task: Path, environment_dir: Path, environment: dict, settings: dict, mode: str,
                    role: str = "solver") -> dict:
        """One trial: run the mode, then verify. `mode` is replay, nop, tool_calling or conversation.
        It holds one of the run's trial slots from the run through its verification."""
        job = f"{key}-{name}"
        root = self.store.layout.evaluations / key
        directory, saved = root / name, root / f"{name}.json"
        if saved.is_file() and read_json(saved).get("graded"):
            ledger.ensure(self.store, key, name, saved)
            return read_json(saved)  # durable evidence; nothing is bought twice
        started = time.monotonic()
        async with self.slot():
            attempt = await self.judged(job, task, environment_dir, environment, settings, mode, directory, role)
        attempt.update(trial=str(directory), elapsed_s=round(time.monotonic() - started, 3))
        if "stop_reason" in attempt and mode in ("tool_calling", "conversation"):
            try:
                self.store.reload()
            except OSError:
                pass
            gateway_port = (self.store.data.get("services") or {}).get("gateway", {}).get("port")
            if gateway_port is None and self.config.harbor.gateway_process:
                gateway_port = self.config.harbor.gateway_port
            if gateway_port is None:
                raise KeyError("gateway")
            base = f"http://127.0.0.1:{gateway_port}"
            if not await wait_drained(base, job):
                attempt.update(graded=False, problem="model recording is still in flight")
            log = self.store.layout.trial_calls / f"{job}.jsonl"
            attempt["log"] = str(log)
            if log.is_file():
                attempt["record_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
        write_json(saved, attempt)
        if attempt.get("graded"):
            ledger.record(self.store, key, name, saved)
        return attempt

    async def judged(self, job: str, task: Path, environment_dir: Path, environment: dict, settings: dict, mode: str,
                     directory: Path, role: str = "solver") -> dict:
        """The run and its verdict. Each is kept once done: a finished run is never bought again,
        and a verdict already reached is not asked for again while only its recording is awaited."""
        root, name = directory.parent, directory.name
        ran, verified = root / f"{name}.ran.json", root / f"{name}.verify.json"
        label = f"{self.store.data['id']}-{secrets.token_hex(4)}"
        if ran.is_file() and read_json(ran).get("stop_reason") not in UNSCORED and (directory / "out/result.json").is_file():
            result = read_json(directory / "out/result.json")
        else:
            verified.unlink(missing_ok=True)
            if self.store.layout.stop.exists():
                raise ConfigError("production stop requested; no new trial started")
            spec, keys = self.spec(job, task, mode, environment, settings, role)
            if mode in ("tool_calling", "conversation"):
                # A run bought again (the last one failed on a service) gets a recording of its own;
                # the failed one is kept beside it, still counted in usage.
                recording = self.store.layout.trial_calls / f"{job}.jsonl"
                if recording.is_file():
                    recording.rename(recording.with_name(f"{job}.abandoned-{time.time_ns()}.jsonl"))
            write_json(root / f"{name}.spec.json", spec)  # for inspection; the keys are not in it
            try:
                result, log = await self._run(label, spec, keys, environment_dir, task, directory / "out")
            except ContainerError as exc:
                result, log = None, str(exc)
            if result is not None:
                write_json(ran, {field: result.get(field) for field in ("stop_reason", "error", "agent_tool_calls", "user_turns", "model_calls")})
            write_text(directory / "runner.log", log)
            if result is None:
                return {"graded": False, "passed": False, "score": None, "problem": f"the runner produced no result: {clip(log, 1500)}"}
        reason = result.get("stop_reason")
        attempt = {"stop_reason": reason, "agent_tool_calls": result.get("agent_tool_calls", 0),
                   "user_turns": result.get("user_turns", 0), "model_calls": result.get("model_calls", 0)}
        if reason in UNSCORED:
            attempt.update(graded=False, passed=False, score=None, problem=clip(str(result.get("error", reason)), 1500))
        elif reason == "environment_error":
            # The task's seed, solution or tools do not work: the producer fixes this, not the operator.
            write_text(directory / "verifier/test-stdout.txt", str(result.get("error", "")))
            attempt.update(graded=True, passed=False, score=0.0, problem=clip(str(result.get("error", reason)), 1500))
        elif reason == "context_exhausted":
            write_text(directory / "verifier/test-stdout.txt", "The conversation no longer fit the model's context.")
            attempt.update(graded=True, passed=False, score=0.0,
                           problem="the solver's conversation outgrew the context; use less data or give tools paging and filters")
        elif verified.is_file():
            attempt.update(read_json(verified))
        else:
            try:
                verdict = await self.verify(directory, task, environment_dir, label)
            except ContainerError as exc:
                verdict = {"graded": False, "passed": False, "score": None, "problem": str(exc)}
            if verdict.get("graded"):
                write_json(verified, verdict)
            attempt.update(verdict)
        return attempt

    async def tools(self, environment_dir: Path, environment: dict) -> dict:
        """The tools an environment offers on each side, as its servers list them; found once per
        environment, whichever submission asks first."""
        cache = self.store.layout.evaluations / f"environment-{environment_dir.name}" / "tools.json"
        if cache.is_file():
            return read_json(cache)
        async with slot(self.store.layout.slots, f"tools-{environment_dir.name}", lambda: 1):
            if cache.is_file():
                return read_json(cache)
            spec = {"mode": "tools", "environment": environment, "task": {}, "system_prompt": "", "limits": CHECK_LIMITS}
            empty = self.store.layout.empty_task
            empty.mkdir(parents=True, exist_ok=True)
            async with self.slot():
                result, log = await self._run(f"{self.store.data['id']}-tools-{secrets.token_hex(4)}", spec, {}, environment_dir,
                                              empty, cache.parent / "out")
            if not result or result.get("stop_reason") != "tools":
                raise ConfigError("the environment's servers did not start: " + clip(str((result or {}).get("error") or log), 1500))
            tools = {side: [{"name": tool["name"], "description": tool.get("description", ""), "inputSchema": tool.get("inputSchema")}
                            for tool in result["tools"].get(side, [])] for side in ("agent", "user")}
            write_json(cache, tools)
            return tools

    async def check(self, task: Path, environment_dir: Path, environment: dict, settings: dict, directory: Path) -> list[str]:
        """Unscored self-test of a task without a model: the reference passes, doing nothing fails."""
        async with self.slot():
            return await self._check(task, environment_dir, environment, settings, directory)

    async def _check(self, task: Path, environment_dir: Path, environment: dict, settings: dict, directory: Path) -> list[str]:
        problems = []
        for mode in ("replay", "nop"):
            spec, _ = self.spec("check", task, mode, environment, {**settings, "max_tool_calls": 1000})
            label = f"{self.store.data['id']}-check-{secrets.token_hex(4)}"
            result, log = await self._run(label, spec, {}, environment_dir, task, directory / mode / "out")
            if result is None or result.get("stop_reason") == "environment_error":
                problems.append(f"{mode}: {clip(str((result or {}).get('error') or log), 1500)}")
                continue
            verdict = await self.verify(directory / mode, task, environment_dir, label)
            if mode == "replay" and not verdict.get("passed"):
                problems.append(f"the reference fails its verifier: {verdict.get('problem') or verdict.get('reason') or ''}\n"
                                + clip((directory / mode / "verifier/test-stdout.txt").read_text(encoding='utf-8', errors='replace'), 1500))
            if mode == "nop" and verdict.get("passed"):
                problems.append("doing nothing passes: the verifier does not require the work")
            if mode == "nop" and not verdict.get("graded"):
                problems.append(f"the verifier could not judge doing nothing: {verdict.get('problem')}")
        return problems

    async def replay_only(self, task: Path, environment_dir: Path, environment: dict, settings: dict, directory: Path) -> dict:
        """Fast unscored replay of the reference solution only, returning verifier verdict and state diff."""
        async with self.slot():
            spec, _ = self.spec("check", task, "replay", environment, {**settings, "max_tool_calls": 1000})
            label = f"{self.store.data['id']}-replay-{secrets.token_hex(4)}"
            result, log = await self._run(label, spec, {}, environment_dir, task, directory / "replay" / "out")
            if result is None or result.get("stop_reason") == "environment_error":
                return {"problems": [f"replay: {clip(str((result or {}).get('error') or log), 1500)}"], "changed_files": []}
            verdict = await self.verify(directory / "replay", task, environment_dir, label)
            problems = []
            if not verdict.get("passed"):
                problems.append(f"the reference fails its verifier: {verdict.get('problem') or verdict.get('reason') or ''}\n"
                                + clip((directory / "replay" / "verifier/test-stdout.txt").read_text(encoding='utf-8', errors='replace'), 1500))
            before = exported(directory / "replay" / "out" / ".initial") if (directory / "replay" / "out" / ".initial").is_dir() else {}
            after = exported(directory / "replay" / "out")
            changed = sorted(name for name in set(before) | set(after) if before.get(name) != after.get(name))
            return {"problems": problems, "changed_files": changed, "reason": verdict.get("reason")}

    async def ablation(self, task: Path, environment_dir: Path, environment: dict, settings: dict, reference: Path,
                       directory: Path, *, max_parallel: int = 4) -> dict:
        """Replay the reference without each of its agent steps in turn (bounded concurrency across
        trial slots), and find steps whose removal changes exported state while the verifier still
        passes: work the verifier does not require. A step later steps depend on (the replay fails
        without it) or that changes nothing (a read) is passed over."""
        import asyncio
        steps = load_solution(task).get("steps", [])
        wanted = exported(reference)
        indices = [i for i, step in enumerate(steps) if step.get("side", "agent") == "agent"]
        sem = asyncio.Semaphore(max(1, max_parallel))

        async def check_step(index: int) -> tuple[bool, dict | None]:
            spec, _ = self.spec("check", task, "replay", environment, {**settings, "max_tool_calls": 1000})
            spec["task"]["solution"] = {**spec["task"]["solution"], "steps": steps[:index] + steps[index + 1:]}
            label = f"{self.store.data['id']}-ablate-{secrets.token_hex(4)}"
            run_dir = directory / f"without-{index + 1:03}"
            async with sem:
                async with self.slot():
                    result, _ = await self._run(label, spec, {}, environment_dir, task, run_dir / "out")
                    if result is None or result.get("stop_reason") != "replayed" or exported(run_dir / "out") == wanted:
                        return False, None
                    verdict = await self.verify(run_dir, task, environment_dir, label)
            if verdict.get("passed"):
                return True, {"step": index + 1, "tool": steps[index].get("tool")}
            return True, None

        results = await asyncio.gather(*(check_step(index) for index in indices[:ABLATION_STEPS]))
        checked = sum(1 for did, _ in results if did)
        unrequired = [item for _, item in results if item is not None]
        return {"steps": len(indices), "checked": checked, "unchecked": max(0, len(indices) - ABLATION_STEPS),
                "unrequired": unrequired}

    async def selftests(self, environment_dir: Path, environment: dict, cases: list[Path], directory: Path) -> list[str]:
        """Every selftest's reference passes, and twice alike."""
        async with self.slot():
            return await self._selftests(environment_dir, environment, cases, directory)

    async def _selftests(self, environment_dir: Path, environment: dict, cases: list[Path], directory: Path) -> list[str]:
        problems = []
        for case in cases:
            states = []
            for index in (1, 2):
                spec, _ = self.spec("check", case, "replay", environment, {"max_tool_calls": 1000})
                label = f"{self.store.data['id']}-self-{secrets.token_hex(4)}"
                run_dir = directory / case.name / str(index)
                result, log = await self._run(label, spec, {}, environment_dir, case, run_dir / "out")
                if result is None or result.get("stop_reason") == "environment_error":
                    problems.append(f"{case.name}: {clip(str((result or {}).get('error') or log), 1500)}")
                    break
                verdict = await self.verify(run_dir, case, environment_dir, label)
                if not verdict.get("passed"):
                    problems.append(f"{case.name}: the reference fails: {verdict.get('problem') or verdict.get('reason') or ''}")
                    break
                states.append(exported(run_dir / "out"))
            if len(states) == 2 and states[0] != states[1]:
                problems.append(f"{case.name}: repeating the reference left different state")
        return problems
