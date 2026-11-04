"""Native Harbor jobs and result interpretation. No task execution in this module."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import shutil
from pathlib import Path
import re
import time
from datetime import datetime
import tomllib

import yaml

from trajevo.core.config import Config, ConfigError
from trajevo.agents.deployment import RUNTIME_IMAGE, Deployment
from trajevo.core.fsutil import read_json, write_json
from trajevo.data.gateway import wait_drained
from trajevo.core.process import host_env, process_alive, run
from trajevo.core.state import Store

# `harbor check` caps its reviewer at the 30 minutes in its own task template. TrajEvo deadlines are
# optional (harbor.timeout_s bounds the whole command), so a slow judge is not cut off either.
REVIEW_TIMEOUT_MULTIPLIER = 1000
# The Claude Code and Codex versions baked into the runtime image; Harbor must not install others.
HARNESS_VERSIONS = {"claude-code": "2.1.201", "codex": "0.164.0"}
AGENT_FAILURES = {"AgentTimeoutError", "AgentSafetyRefusalError", "NonZeroAgentExitCodeError"}
JUDGE_ERROR = ("reward-details.json reports an error: `error`/`errors` keys mean the grader itself failed; "
               "record why an output is wrong or missing under another key, e.g. `reason`")


def validate_task(task: Path, config: Config) -> dict:
    """TrajEvo policy beyond `harbor lint`: references, approved images and host isolation."""
    for relative in ("solution/solve.sh", "tests/test.sh"):
        if not (task / relative).is_file():
            raise ConfigError(f"task is missing {relative}")
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8-sig"))
    verifier = data.get("verifier", {})
    approved = set(config.harbor.approved_images)
    for file in sorted(task.rglob("*Dockerfile*")):
        if not file.is_file():
            continue
        stages = set()
        for line in file.read_text(encoding="utf-8").splitlines():
            words = line.strip().split()
            if words and words[0].upper() == "FROM":
                base = words[1]
                if base not in approved | stages:
                    raise ConfigError(f"{file.name}: base image is not approved: {base}")
                if len(words) >= 4 and words[-2].upper() == "AS":
                    stages.add(words[-1])
            for base in re.findall(r"--from=([^\s]+)", line):
                if base not in approved | stages and not base.isdigit():
                    raise ConfigError("external COPY images must also be approved")
    for environment in (data.get("environment", {}), verifier.get("environment", {})):
        image = environment.get("docker_image")
        if image and image not in approved:
            raise ConfigError(f"prebuilt image is not approved: {image}")
    for file in task.rglob("*compose.y*ml"):
        text = file.read_text(encoding="utf-8")
        if "${" in text:
            raise ConfigError("authored Compose must not interpolate host environment variables")
        compose = yaml.safe_load(text) or {}
        for volume in compose.get("volumes", {}).values():
            if isinstance(volume, dict) and (volume.get("external") or volume.get("driver_opts")):
                raise ConfigError("task volumes cannot bind external host data")
        for kind in ("configs", "secrets"):
            for value in compose.get(kind, {}).values():
                if not isinstance(value, dict) or value.get("external"):
                    raise ConfigError("task Compose cannot use external host configs/secrets")
                if value.get("file") and not (file.parent / value["file"]).resolve().is_relative_to((task / "environment").resolve()):
                    raise ConfigError("task configs/secrets must remain inside environment/")
        for service in compose.get("services", {}).values():
            if service.get("devices") or any(service.get(k) == "host" for k in ("network_mode", "pid", "ipc")):
                raise ConfigError("task Compose services cannot request host devices or namespaces")
            if service.get("image") and service["image"] not in approved:
                raise ConfigError(f"Compose image is not approved: {service['image']}")
            build = service.get("build")
            context = build.get("context", ".") if isinstance(build, dict) else build
            if context and not (file.parent / context).resolve().is_relative_to((task / "environment").resolve()):
                raise ConfigError("Compose build contexts must stay within environment/")
            for volume in service.get("volumes", []):
                source = volume.get("source", "") if isinstance(volume, dict) else volume.split(":")[0]
                if source.startswith(("/", "~")) or (":" in source) or ".." in Path(source).parts:
                    raise ConfigError("task services cannot mount arbitrary host paths")
    return data


def judge_error(value: object) -> bool:
    if isinstance(value, dict):
        return any(bool(v) if k in ("error", "errors") else judge_error(v) for k, v in value.items())
    return any(judge_error(v) for v in value) if isinstance(value, list) else False


def read_trial(path: Path) -> dict:
    data = read_json(path / "result.json")
    error = data.get("exception_info") or {}
    kind = error.get("exception_type")
    base = {"trial": str(path), "exception": error or None, "graded": False, "passed": False, "score": None}
    if kind:
        if kind in AGENT_FAILURES:
            base.update(graded=True, score=0.0)
        return base
    details = path / "verifier/reward-details.json"
    if details.exists() and judge_error(read_json(details)):
        return {**base, "problem": JUDGE_ERROR}
    rewards = (data.get("verifier_result") or {}).get("rewards")
    if not isinstance(rewards, dict) or not rewards or any(
        isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in rewards.values()
    ):
        return {**base, "problem": "missing or invalid numeric rewards"}
    strict = rewards.get("task_completed_correctly")
    if strict is not None and strict not in (0, 1):
        return {**base, "problem": "task_completed_correctly must be binary"}
    passed = strict == 1 if strict is not None else all(v == 1 for v in rewards.values())
    score = rewards.get("partial_credit", rewards.get("reward", int(passed)))
    if not 0 <= score <= 1:
        return {**base, "problem": "partial score must be in [0,1]"}
    manifest = path / "artifacts/manifest.json"
    if passed and manifest.exists() and any(x.get("status") in ("failed", "skipped") for x in read_json(manifest)):
        return {**base, "problem": "required artifact collection failed"}
    return {**base, "graded": True, "passed": passed, "score": score, "rewards": rewards}


def _review_result(report: Path, ignore: list[str]) -> dict:
    try:
        results = read_json(report).get("results") or []
    except (ValueError, AttributeError):
        return {"graded": False, "passed": False, "problem": "review report is unreadable"}
    if len(results) != 1 or results[0].get("error") or not results[0].get("checks"):
        problem = results[0].get("error") if len(results) == 1 else None
        return {"graded": False, "passed": False, "problem": (problem or "review produced no checks")[-2000:]}
    checks = results[0]["checks"]
    failed = [{"criterion": name, "explanation": check.get("explanation", "")}
              for name, check in checks.items() if check.get("outcome") == "fail" and name not in ignore]
    return {"graded": True, "passed": not failed, "failed": failed,
            "outcomes": {name: check.get("outcome") for name, check in checks.items()}}


class Harbor:
    def __init__(self, store: Store, config: Config, deployment: Deployment):
        self.store, self.config, self.deployment = store, config, deployment
        self.retry_failed = False

    async def preflight(self) -> None:
        version = (await run(self.config.harbor.command + ["--version"])).strip()
        if version != self.config.harbor.version:
            raise ConfigError(f"Harbor {self.config.harbor.version} required; found {version}")
        self.store.data["harbor_version"] = version
        self.store.save()

    async def lint(self, task: Path) -> list[str]:
        """Harbor's default static task rules; any finding makes the package invalid."""
        ignore = [arg for rule in self.config.harbor.lint_ignore for arg in ("--ignore", rule)]
        output = await run(self.config.harbor.command + ["lint", "--json", *ignore, str(task)],
                           env=host_env(), separate_stderr=True, check=False, timeout=120)
        try:
            findings = json.loads(output)
        except ValueError as exc:
            raise RuntimeError(f"harbor lint reported no findings list: {output[-500:]}") from exc
        problems = []
        for finding in findings:
            path = Path(finding.get("path") or task)
            where = path.relative_to(task).as_posix() if path.is_relative_to(task) else path.name
            line = f":{finding['line']}" if finding.get("line") else ""
            problems.append(f"{finding['rule']} ({where}{line}): {finding['message']}")
        return problems

    def solver_env(self) -> dict[str, str]:
        """Claude Code compacts the solver's context at the export limit, so a long run becomes several
        segments of trainable length instead of one too long to keep."""
        role = self.config.role("solver")
        window = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(self.config.export.max_tokens)} if role.harness == "claude-code" else {}
        return {**window, **role.options.get("env", {})}

    def agent(self, role_name: str, log_id: str) -> tuple[dict, dict]:
        role = self.config.role(role_name)
        env = self.deployment.model_env(role_name, log_id)
        external = role.harness == "terminus-2"
        key = f"TRAJEVO_{role_name.upper()}_KEY"
        anthropic = role.harness == "claude-code" or external
        variable = "ANTHROPIC_API_KEY" if anthropic else "OPENAI_API_KEY"
        base = "ANTHROPIC_BASE_URL" if anthropic else "OPENAI_BASE_URL"
        defaults = {"record_terminal_session": False, "model_info": {"max_input_tokens": 131072, "max_output_tokens": 8192}} if external else {
            "version": HARNESS_VERSIONS[role.harness]}
        return {"name": role.harness, "model_name": "anthropic/" + role.model if external else role.model, "base_url": env[base],
                "model_api_key_name": key, "model_api_format": "anthropic_messages" if anthropic else "openai_responses",
                "skip_model_parsing": not external, "kwargs": {**defaults, **{k: v for k, v in role.options.items() if k != "env"}},
                "env": {**(self.solver_env() if role_name == "solver" else role.options.get("env", {})), key: "${" + key + "}"}}, {key: env[variable]}

    async def _wait_for(self, pid_file: Path, what: str) -> None:
        """Wait for a detached Harbor command that an interrupted TrajEvo process left running, so its
        paid work is collected instead of bought again. `harbor.timeout_s` bounds the wait."""
        deadline = None if self.config.harbor.timeout_s is None else time.monotonic() + self.config.harbor.timeout_s
        while True:
            running = read_json(pid_file) if pid_file.exists() else {}
            if not (running.get("running") and process_alive(running["pid"], running.get("created"))):
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(f"{what} is still running; no second executor was started")
            await asyncio.sleep(1)

    def _may_buy(self, what: str) -> None:
        """Every paid launch, first attempts and retries alike, honours a requested stop."""
        if (self.store.root / "private/stop").exists():
            raise RuntimeError(f"production stop requested; no new Harbor {what} started")

    def _archive(self, directory: Path, job_id: str) -> None:
        history = self.store.root / "private/failed-trials" / job_id / str(time.time_ns())
        history.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(directory, history)

    async def review(self, key: str, task: Path) -> dict:
        """Native `harbor check` rubric review of a frozen revision, before any paid trial."""
        job_id = f"{key}-review"
        root = self.store.root / "evaluations" / key
        directory, report = root / "review", root / "review/check_report.json"
        control = self.store.root / "private/jobs" / job_id
        pid_file = control.with_suffix(".pid.json")
        # Wait even before Harbor creates its directory: an interrupted launch may still be starting up.
        await self._wait_for(pid_file, "Harbor review")
        if self.retry_failed and directory.exists() and not (report.exists() and _review_result(report, [])["graded"]):
            # Explicit operator resume authorizes a new review after a finished unscored one; keep the evidence.
            self._archive(directory, job_id)
        if not directory.exists():
            self._may_buy("review")
            role = self.config.role("judge")
            env = self.deployment.model_env("judge", job_id)
            secret = "TRAJEVO_REVIEW_KEY"
            agent_env = {**env, "ANTHROPIC_API_KEY": "${" + secret + "}", "OPENAI_API_KEY": "${" + secret + "}"}
            rubric = self.config.harbor.review_rubric
            # Run the check agent in the prebuilt runtime image: its pinned Claude Code/Codex
            # satisfy Harbor's installer, so no review downloads its harness again.
            overlay = control.with_suffix(".compose.yaml")
            overlay.parent.mkdir(parents=True, exist_ok=True)
            overlay.write_text(f"services:\n  main:\n    image: {RUNTIME_IMAGE}\n", encoding="utf-8")
            base = control.with_suffix(".job.json")
            write_json(base, {"agent_timeout_multiplier": REVIEW_TIMEOUT_MULTIPLIER})
            argv = [*self.config.harbor.command, "check", str(task), "-o", str(root), "--job-name", "review", "-q", "-c", str(base),
                    "-a", role.harness, "-m", ("anthropic/" if role.harness == "terminus-2" else "") + role.model,
                    "--ek", "extra_docker_compose=" + json.dumps([str(overlay)]),
                    *(["--ak", "version=" + HARNESS_VERSIONS[role.harness]]
                      if role.harness != "terminus-2" else []),
                    *(["-r", str(Path(self.store.data["cwd"]) / rubric)] if rubric else []),
                    *[arg for name, value in agent_env.items() for arg in ("--ae", f"{name}={value}")]]
            await run(argv, env=host_env({secret: env["ANTHROPIC_API_KEY"]}), timeout=self.config.harbor.timeout_s,
                      log=control.with_suffix(".log"), pid_file=pid_file, check=False, detach=True)
        if not report.exists():
            raise RuntimeError(f"incomplete Harbor review: {directory}; no implicit second paid review")
        result = {**_review_result(report, self.config.harbor.review_ignore), "job": str(directory)}
        write_json(root / "review.json", result)
        return result

    async def job(self, key: str, task: Path, name: str, *, user: bool = False, persona: str | None = None) -> dict:
        job_id = f"{key}-{name}"
        root = self.store.root / "evaluations" / key
        directory = root / name
        model_env = {}
        agent = {"name": name} if name in ("oracle", "nop") else None
        if agent is None:
            agent, model_env = self.agent("solver", job_id)
        judge_env = self.deployment.model_env("judge", job_id + "-judge")
        payload = {"job_name": name, "jobs_dir": str(root), "n_attempts": 1, "n_concurrent_trials": 1,
            "retry": {"max_retries": self.config.harbor.retries}, "quiet": True,
            "environment": self.config.harbor.environment,
            "agents": [agent], "tasks": [{"path": str(task)}],
            "verifier": {"env": {"LITELLM_DROP_PARAMS": "true", **self.config.role("judge").options.get("env", {}),
                "ANTHROPIC_BASE_URL": judge_env["ANTHROPIC_BASE_URL"],
                "ANTHROPIC_API_KEY": "${TRAJEVO_JUDGE_KEY}", "OPENAI_API_KEY": "${TRAJEVO_JUDGE_KEY}",
                "OPENAI_BASE_URL": judge_env["OPENAI_BASE_URL"],
                "REWARDKIT_JUDGE": self.config.role("judge").options.get("judge", "anthropic/" + self.config.role("judge").model),
                "REWARDKIT_MODEL": self.config.role("judge").model}},
        }
        model_env["TRAJEVO_JUDGE_KEY"] = judge_env["ANTHROPIC_API_KEY"]
        if user and name not in ("oracle", "nop"):
            user_agent, user_env = self.agent("user", job_id + "-user")
            if self.config.role("user").harness == "terminus-2":
                # Terminus creates its tmux shell during setup, before Harbor's
                # bridge exec overlay. Seed target auth in that shell; the user's
                # host-side model keeps its distinct connection/custom key.
                target_env = {**self.solver_env(),
                    "ANTHROPIC_BASE_URL": agent["base_url"], "OPENAI_BASE_URL": agent["base_url"],
                    "ANTHROPIC_API_KEY": "${TRAJEVO_SOLVER_KEY}", "OPENAI_API_KEY": "${TRAJEVO_SOLVER_KEY}"}
                user_agent["env"] = {**target_env, **user_agent["env"]}
            payload["user_agent"] = {**user_agent, "bridge": {"kind": "acp"}}
            if persona:
                path = (task / persona).resolve()
                if not path.is_relative_to(task.resolve()) or not path.is_file():
                    raise ConfigError("persona must be a file inside the submitted task")
                payload["user_agent"]["user_persona_path"] = str(path)
            model_env.update(user_env)
        control = self.store.root / "private/jobs" / f"{job_id}.json"
        write_json(control, payload)
        started = time.monotonic()
        pid_file = control.with_suffix(".pid.json")
        paid = {"env": host_env(model_env), "timeout": self.config.harbor.timeout_s, "pid_file": pid_file, "detach": True}

        def finished() -> bool:
            return (directory / "result.json").exists() and bool(read_json(directory / "result.json").get("finished_at"))

        # A previous TrajEvo process may have left this job running, possibly still starting up.
        await self._wait_for(pid_file, "Harbor job")
        if directory.exists() and not finished():
            if not pid_file.exists():
                raise RuntimeError("unfinished Harbor job has no process evidence; inspect it before resuming")
            if not finished():
                if not list(directory.glob("*/config.json")):
                    # Native CLI failed before any trial existed: resume pending work, not a second attempt.
                    self._may_buy("job")
                    await run(self.config.harbor.command + ["jobs", "resume", "-p", str(directory)],
                              log=control.with_suffix(".resume.log"), **paid)
                elif self.retry_failed:
                    # Its executor died mid-trial (stopped or killed); continuing authorizes buying it again.
                    self._archive(directory, job_id)
        if not directory.exists():
            self._may_buy("job")
            await run(self.config.harbor.command + ["run", "--config", str(control), "--yes"],
                      log=self.store.root / "private/jobs" / f"{job_id}.log", **paid)
        paths = sorted(p.parent for p in directory.glob("*/result.json"))
        if not (directory / "result.json").exists() or len(paths) != 1:
            raise RuntimeError(f"incomplete Harbor job: {directory}; no implicit second paid attempt "
                               "(continuing the run retries it)")
        result = read_trial(paths[0])
        kind = (result.get("exception") or {}).get("exception_type", "")
        if self.retry_failed and not result["graded"] and kind and not any(x in kind for x in ("Verifier", "Reward")):
            # Explicit operator resume authorizes a new attempt after a definite infrastructure error.
            # Keep the native evidence that Harbor's error filter removes.
            history = self.store.root / "private/failed-trials" / job_id / str(time.time_ns())
            shutil.copytree(paths[0], history)
            self._may_buy("job")
            await run(self.config.harbor.command + ["jobs", "resume", "-p", str(directory), "-f", kind],
                      log=control.with_suffix(".resume.log"), **paid)
            paths = sorted(p.parent for p in directory.glob("*/result.json"))
            if len(paths) != 1:
                raise RuntimeError("native retry did not produce exactly one trial")
            result = read_trial(paths[0])
        regrades = sorted(root.glob(name + "-regrade-*"))
        for previous in regrades:
            await self._wait_for(control.with_name(job_id + previous.name[len(name):] + ".pid.json"), "Harbor regrade")
            trials = list(previous.glob("*/result.json"))
            if len(trials) == 1 and (previous / "result.json").exists():
                result = read_trial(trials[0].parent)
        # `harbor.retries` regrades in total across restarts; an explicit continue authorizes one more.
        for index in range(max(self.config.harbor.retries - len(regrades), int(self.retry_failed))):
            kind = (result.get("exception") or {}).get("exception_type", "")
            can_regrade = not result["graded"] and ("Verifier" in kind or "Reward" in kind or result.get("problem") == JUDGE_ERROR)
            if not can_regrade:
                break
            regrade_name = f"{name}-regrade-{len(regrades) + index + 1:03}"
            regrade = {**payload, "job_name": regrade_name,
                       "source_jobs": [{"type": "local", "action": "regrade", "path": str(directory)}]}
            regrade_config = control.with_name(job_id + f"-regrade-{len(regrades) + index + 1:03}.json")
            write_json(regrade_config, regrade)
            self._may_buy("regrade")
            await run(self.config.harbor.command + ["run", "--config", str(regrade_config), "--yes"],
                      log=regrade_config.with_suffix(".log"), **{**paid, "pid_file": regrade_config.with_suffix(".pid.json")})
            trials = list((root / regrade_name).glob("*/result.json"))
            if len(trials) != 1:
                raise RuntimeError("native regrade did not produce one result")
            result = read_trial(trials[0].parent)
        base = f"http://127.0.0.1:{self.store.data['services']['gateway']['port']}"
        if not await wait_drained(base, job_id):
            return {**result, "graded": False, "problem": "model recording is still in flight"}
        native = read_json(directory / "result.json")
        elapsed = (datetime.fromisoformat(native["finished_at"]) - datetime.fromisoformat(native["started_at"])).total_seconds() if native.get("finished_at") and native.get("started_at") else time.monotonic() - started
        result.update(log=str(self.store.root / "private/records" / f"{job_id}.jsonl"),
                      elapsed_s=round(elapsed, 3), job=str(directory))
        log = Path(result["log"])
        if log.is_file():
            result["record_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
        write_json(root / f"{name}.json", result)
        return result

    async def evaluate(self, key: str, task: Path, *, user: bool = False, persona: str | None = None) -> dict:
        review = await self.review(key, task) if self.config.harbor.review else None
        if review and not (review["graded"] and review["passed"]):
            # A task that fails its rubric review buys no reference or solver trials.
            return {"review": review, "attempts": [], "accepted": False, "pass_rate": None}
        oracle = await self.job(key, task, "oracle")
        nop = await self.job(key, task, "nop")
        attempts = []
        references_pass = oracle["graded"] and oracle["passed"] and nop["graded"] and not nop["passed"]
        if references_pass:
            for index in range(self.config.harbor.attempts):
                attempts.append(await self.job(key, task, f"solver-{index + 1:03}", user=user, persona=persona))
        graded = [x for x in attempts if x["graded"]]
        return {"review": review, "oracle": oracle, "nop": nop, "attempts": attempts,
                "accepted": bool(references_pass and any(x["graded"] and x["passed"] for x in attempts)),
                "pass_rate": sum(x["passed"] for x in graded) / len(graded) if graded else None}
