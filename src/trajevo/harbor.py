"""Native Harbor jobs and result interpretation. No task execution in this module."""
from __future__ import annotations

import json
import asyncio
import math
import hashlib
import os
import shutil
from pathlib import Path
import re
import time
from datetime import datetime
import tomllib

import yaml

from trajevo.config import Config, ConfigError
from trajevo.deployment import Deployment
from trajevo.fsutil import read_json, write_json
from trajevo.gateway import wait_drained
from trajevo.process import host_env, run
from trajevo.state import Store

AGENT_FAILURES = {"AgentTimeoutError", "AgentSafetyRefusalError", "NonZeroAgentExitCodeError"}


def validate_task(task: Path, config: Config) -> dict:
    for relative in ("task.toml", "instruction.md", "solution/solve.sh", "tests/test.sh"):
        if not (task / relative).is_file():
            raise ConfigError(f"task is missing {relative}")
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8-sig"))
    verifier = data.get("verifier", {})
    if verifier.get("environment_mode") == "shared" or not (
        verifier.get("environment_mode") == "separate" or verifier.get("environment")):
        raise ConfigError("use an explicit separate verifier environment")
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
            if any(service.get(k) for k in ("privileged", "devices", "cap_add")) or any(
                service.get(k) == "host" for k in ("network_mode", "pid", "ipc")):
                raise ConfigError("task Compose services cannot request host privileges")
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
        return {**base, "problem": "judge reported an error"}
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

    def agent(self, role_name: str, log_id: str) -> tuple[dict, dict]:
        role = self.config.role(role_name)
        env = self.deployment.model_env(role_name, log_id)
        external = role.harness == "terminus-2"
        key = f"TRAJEVO_{role_name.upper()}_KEY"
        anthropic = role.harness == "claude-code" or external
        variable = "ANTHROPIC_API_KEY" if anthropic else "OPENAI_API_KEY"
        base = "ANTHROPIC_BASE_URL" if anthropic else "OPENAI_BASE_URL"
        defaults = {"record_terminal_session": False, "model_info": {"max_input_tokens": 131072, "max_output_tokens": 8192}} if external else {
            "version": "2.1.201" if role.harness == "claude-code" else "0.164.0"}
        return {"name": role.harness, "model_name": "anthropic/" + role.model if external else role.model, "base_url": env[base],
                "model_api_key_name": key, "model_api_format": "anthropic_messages" if anthropic else "openai_responses",
                "skip_model_parsing": not external, "kwargs": {**defaults, **{k: v for k, v in role.options.items() if k != "env"}},
                "env": {**role.options.get("env", {}), key: "${" + key + "}"}}, {key: env[variable]}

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
                target_env = {**self.config.role("solver").options.get("env", {}),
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
        if not directory.exists():
            if (self.store.root / "private/stop").exists():
                raise RuntimeError("production stop requested; no new Harbor job started")
            await run(self.config.harbor.command + ["run", "--config", str(control), "--yes"],
                      env=host_env(model_env), timeout=self.config.harbor.timeout_s,
                      log=self.store.root / "private/jobs" / f"{job_id}.log", pid_file=pid_file)
        elif not (read_json(directory / "result.json").get("finished_at") if (directory / "result.json").exists() else False):
            running = read_json(pid_file) if pid_file.exists() else {}
            deadline = time.monotonic() + self.config.harbor.timeout_s if self.config.harbor.timeout_s is not None else None
            while running.get("running") and (deadline is None or time.monotonic() < deadline):
                try:
                    os.kill(running["pid"], 0)
                except OSError:
                    break
                await asyncio.sleep(1)
                running = read_json(pid_file)
            if not pid_file.exists():
                raise RuntimeError("unfinished Harbor job has no process evidence; inspect it before resuming")
            if running.get("running"):
                try:
                    os.kill(running["pid"], 0)
                except OSError:
                    pass
                else:
                    raise RuntimeError("Harbor job is still running; no second executor was started")
            if not list(directory.glob("*/config.json")):
                # Native CLI failed before any trial existed: resume pending work, not a second attempt.
                await run(self.config.harbor.command + ["jobs", "resume", "-p", str(directory)],
                          env=host_env(model_env), timeout=self.config.harbor.timeout_s,
                          log=control.with_suffix(".resume.log"), pid_file=pid_file)
        paths = sorted(p.parent for p in directory.glob("*/result.json"))
        if not (directory / "result.json").exists() or len(paths) != 1:
            raise RuntimeError(f"incomplete Harbor job: {directory}; no implicit second paid attempt")
        result = read_trial(paths[0])
        kind = (result.get("exception") or {}).get("exception_type", "")
        if self.retry_failed and not result["graded"] and kind and not any(x in kind for x in ("Verifier", "Reward")):
            # Explicit operator resume authorizes a new attempt after a definite infrastructure error.
            # Keep the native evidence that Harbor's error filter removes.
            history = self.store.root / "private/failed-trials" / job_id / str(time.time_ns())
            shutil.copytree(paths[0], history)
            await run(self.config.harbor.command + ["jobs", "resume", "-p", str(directory), "-f", kind],
                      env=host_env(model_env), timeout=self.config.harbor.timeout_s,
                      log=control.with_suffix(".resume.log"), pid_file=pid_file)
            paths = sorted(p.parent for p in directory.glob("*/result.json"))
            if len(paths) != 1:
                raise RuntimeError("native retry did not produce exactly one trial")
            result = read_trial(paths[0])
        regrades = sorted(root.glob(name + "-regrade-*"))
        for previous in regrades:
            trials = list(previous.glob("*/result.json"))
            if len(trials) == 1 and (previous / "result.json").exists():
                result = read_trial(trials[0].parent)
        for index in range(max(self.config.harbor.retries, int(self.retry_failed))):
            kind = (result.get("exception") or {}).get("exception_type", "")
            can_regrade = not result["graded"] and ("Verifier" in kind or "Reward" in kind or "judge" in result.get("problem", ""))
            if not can_regrade:
                break
            regrade_name = f"{name}-regrade-{len(regrades) + index + 1:03}"
            regrade = {**payload, "job_name": regrade_name,
                       "source_jobs": [{"type": "local", "action": "regrade", "path": str(directory)}]}
            regrade_config = control.with_name(job_id + f"-regrade-{len(regrades) + index + 1:03}.json")
            write_json(regrade_config, regrade)
            await run(self.config.harbor.command + ["run", "--config", str(regrade_config), "--yes"],
                      env=host_env(model_env), timeout=self.config.harbor.timeout_s,
                      log=regrade_config.with_suffix(".log"))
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
        oracle = await self.job(key, task, "oracle")
        nop = await self.job(key, task, "nop")
        attempts = []
        references_pass = oracle["graded"] and oracle["passed"] and nop["graded"] and not nop["passed"]
        if references_pass:
            for index in range(self.config.harbor.attempts):
                attempts.append(await self.job(key, task, f"solver-{index + 1:03}", user=user, persona=persona))
        graded = [x for x in attempts if x["graded"]]
        return {"oracle": oracle, "nop": nop, "attempts": attempts,
                "accepted": bool(references_pass and any(x["graded"] and x["passed"] for x in attempts)),
                "pass_rate": sum(x["passed"] for x in graded) / len(graded) if graded else None}
