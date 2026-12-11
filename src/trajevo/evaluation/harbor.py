"""Native Harbor jobs and result interpretation. No task execution in this module."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import shutil
from pathlib import Path
import re
import time
from datetime import datetime
import tomllib

import yaml

from trajevo.core.config import Config, ConfigError
from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.core.fsutil import read_json, write_json
from trajevo.data.gateway import wait_drained
from trajevo.core.process import host_env, process_alive, run
from trajevo.core.state import Store

# The Claude Code and Codex versions baked into the runtime image; Harbor must not install others.
# Read from the image's Dockerfile, the one place they are set.
def _harness_versions() -> dict[str, str]:
    from trajevo.agents.deployment import ASSETS
    text = (ASSETS / "images/runtime.Dockerfile").read_text(encoding="utf-8")
    found = dict(re.findall(r"^ARG (CLAUDE_CODE|CODEX)_VERSION=(\S+)", text, re.M))
    return {"claude-code": found["CLAUDE_CODE"], "codex": found["CODEX"]}


HARNESS_VERSIONS = _harness_versions()
AGENT_FAILURES = {"AgentTimeoutError", "AgentSafetyRefusalError", "NonZeroAgentExitCodeError"}
JUDGE_ERROR = ("reward-details.json reports an error: `error`/`errors` keys mean the grader itself failed; "
               "record why an output is wrong or missing under another key, e.g. `reason`")


def check_dockerfile(file: Path, approved: set[str]) -> None:
    """Every image a Dockerfile builds on must be approved."""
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


def validate_task(task: Path, config: Config, run_images: set[str] | frozenset[str] = frozenset(),
                  reference: bool = True) -> dict:
    """TrajEvo policy beyond `harbor lint`: references, approved images (the configured ones and the
    run's own base images) and host isolation. `reference` is false for a problem imported from a
    benchmark, which has no reference solution to require and never claims to."""
    wanted = ("solution/solve.sh", "tests/test.sh") if reference else ("tests/test.sh",)
    for relative in wanted:
        if not (task / relative).is_file():
            raise ConfigError(f"task is missing {relative}")
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8-sig"))
    verifier = data.get("verifier", {})
    approved = set(config.harbor.approved_images) | set(run_images)
    for file in sorted(task.rglob("*Dockerfile*")):
        if file.is_file():
            check_dockerfile(file, approved)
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


def _polar_runtime_src() -> Path:
    """Locate `third_party/ProRL-Agent-Server/src` beside the repository root so Harbor's external
    process can import `polar.runtime` directly from the git submodule."""
    return Path(__file__).resolve().parents[3] / "third_party/ProRL-Agent-Server/src"


def _sandbox_enabled(sandbox) -> bool:
    return bool(
        sandbox.url
        or (sandbox.rest_api or {}).get("base_url")
        or ((sandbox.fast_init or {}).get("enabled") and (sandbox.fast_init or {}).get("containers"))
    )


def leased_environment(config: Config) -> tuple[dict, dict[str, str]]:
    """How Harbor is told to start remote environments via `polar.runtime.RemoteSshRuntime`
    (`third_party/ProRL-Agent-Server` submodule).

    Harbor runs in its own process, so `leased_env.py` and the submodule's `src/` are put on
    `PYTHONPATH` and the full `RemoteSshRuntime` kwargs (`rest_api`, `ssh`, `fast_init`,
    `gateway_url`) cross as JSON in `TRAJEVO_POLAR_RUNTIME_KWARGS`. With no remote sandbox
    configured, Harbor keeps its own local Docker."""
    sandbox = config.kernel.sandbox
    if not _sandbox_enabled(sandbox):
        return dict(config.harbor.environment), {}
    source = ASSETS / "harbor"
    polar_src = _polar_runtime_src()
    skills = config.kernel.skills_dir or str(ASSETS / "kernel/cannbot/skills.tar.gz")

    rest_api: dict = {
        "base_url": sandbox.url,
        "request_timeout_sec": sandbox.timeout_s,
        "poll_interval_sec": sandbox.poll_interval_s,
        "start_timeout_sec": sandbox.ready_timeout_s,
        "stop_timeout_sec": sandbox.destroy_timeout_s,
        "delete_timeout_sec": sandbox.destroy_timeout_s,
        "create_max_attempts": sandbox.create_retries,
        "create_extra_payload": dict(sandbox.create_fields),
        **dict(sandbox.rest_api or {}),
    }
    if sandbox.token is not None and not rest_api.get("auth_token"):
        rest_api["auth_token"] = sandbox.token.get_secret_value()

    # Translate flat `-o Key=Val` pairs from legacy `ssh_options` into `extra_ssh_options` (`Key=Val`).
    extra_ssh_opts: list[str] = []
    tokens = list(sandbox.ssh_options)
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "-o" and idx + 1 < len(tokens):
            extra_ssh_opts.append(tokens[idx + 1])
            idx += 2
        elif tok.startswith("-o") and len(tok) > 2:
            extra_ssh_opts.append(tok[2:])
            idx += 1
        else:
            extra_ssh_opts.append(tok)
            idx += 1

    ssh_cfg: dict = {
        "user": sandbox.ssh_user,
        "server_alive_interval_sec": sandbox.ssh_keepalive_interval_s,
        "server_alive_count_max": sandbox.ssh_keepalive_count_max,
        "ssh_retry_attempts": sandbox.ssh_retries,
        "ssh_retry_backoff_sec": sandbox.ssh_retry_delay_s,
        "reverse_tunnel_enabled": sandbox.reverse_tunnel_enabled,
        "tunnel_remote_port": sandbox.tunnel_remote_port,
        "exec_detached": True,
        **({"extra_ssh_options": extra_ssh_opts} if extra_ssh_opts else {}),
        **dict(sandbox.ssh or {}),
    }
    if sandbox.key and not ssh_cfg.get("pem_path"):
        ssh_cfg["pem_path"] = str(Path(sandbox.key).expanduser())

    runtime_kwargs: dict = {
        "rest_api": rest_api,
        "ssh": ssh_cfg,
    }
    if sandbox.fast_init:
        runtime_kwargs["fast_init"] = dict(sandbox.fast_init)
    if sandbox.gateway_url:
        runtime_kwargs["gateway_url"] = sandbox.gateway_url

    py_paths = [str(source)]
    if polar_src.is_dir():
        py_paths.append(str(polar_src))
    if existing := os.environ.get("PYTHONPATH", ""):
        py_paths.append(existing)

    env = {
        "TRAJEVO_POLAR_RUNTIME_KWARGS": json.dumps(runtime_kwargs),
        "TRAJEVO_SANDBOX_IMAGE": sandbox.image,
        "TRAJEVO_SANDBOX_WORKDIR": sandbox.workdir,
        "TRAJEVO_SANDBOX_SKILLS": str(Path(skills).expanduser()),
        "TRAJEVO_SANDBOX_INSTALL": "\n".join(sandbox.install),
        "TRAJEVO_SANDBOX_TIMEOUT": str(max(sandbox.timeout_s, 120.0)),
        "PYTHONPATH": os.pathsep.join(py_paths),
    }
    return {"import_path": "leased_env:LeasedEnvironment"}, env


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


class Harbor:
    def __init__(self, store: Store, config: Config, deployment: Deployment):
        self.store, self.config, self.deployment = store, config, deployment
        self.retry_failed = False

    def environment_kind(self) -> str:
        """Which kind of environment this run's jobs start: containers here, or ones a provider
        starts for us. Both wait in the same queue; this only says which is which in a report."""
        return "provider" if _sandbox_enabled(self.config.kernel.sandbox) else str(
            self.config.harbor.environment.get("type", "docker"))

    async def preflight(self) -> None:
        if getattr(self, "checked_version", False):
            return
        version = (await run(self.config.harbor.command + ["--version"])).strip()
        if version != self.config.harbor.version:
            raise ConfigError(f"Harbor {self.config.harbor.version} required; found {version}")
        self.checked_version = True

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
        key = f"TRAJEVO_{role_name.upper()}_KEY"
        anthropic = role.harness == "claude-code"
        variable = "ANTHROPIC_API_KEY" if anthropic else "OPENAI_API_KEY"
        base = "ANTHROPIC_BASE_URL" if anthropic else "OPENAI_BASE_URL"
        return {"name": role.harness, "model_name": role.model, "base_url": env[base],
                "model_api_key_name": key, "model_api_format": "anthropic_messages" if anthropic else "openai_responses",
                "skip_model_parsing": True, "kwargs": {"version": HARNESS_VERSIONS[role.harness], **{k: v for k, v in role.options.items() if k != "env"}},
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
        if self.store.layout.stop.exists():
            raise RuntimeError(f"production stop requested; no new Harbor {what} started")

    def _archive(self, directory: Path, job_id: str) -> None:
        history = self.store.layout.failed_trials / job_id / str(time.time_ns())
        history.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(directory, history)

    async def job(self, key: str, task: Path, name: str, root: Path | None = None) -> dict:
        """One native Harbor job of `task` (oracle, nop or the solver), its evidence under `root`
        (the revision's evaluations by default)."""
        job_id = f"{key}-{name}"
        root = root or self.store.layout.evaluations / key
        directory = root / name
        model_env = {}
        agent = {"name": name} if name in ("oracle", "nop") else None
        if agent is None:
            agent, model_env = self.agent("solver", job_id)
        judge_env = self.deployment.model_env("judge", job_id + "-judge")
        environment, sandbox_env = leased_environment(self.config)
        model_env.update(sandbox_env)
        payload = {"job_name": name, "jobs_dir": str(root), "n_attempts": 1, "n_concurrent_trials": 1,
            "retry": {"max_retries": self.config.harbor.retries}, "quiet": True,
            "environment": environment,
            "agents": [agent], "tasks": [{"path": str(task)}],
            "verifier": {"env": {"LITELLM_DROP_PARAMS": "true", **self.config.role("judge").options.get("env", {}),
                "ANTHROPIC_BASE_URL": judge_env["ANTHROPIC_BASE_URL"],
                "ANTHROPIC_API_KEY": "${TRAJEVO_JUDGE_KEY}", "OPENAI_API_KEY": "${TRAJEVO_JUDGE_KEY}",
                "OPENAI_BASE_URL": judge_env["OPENAI_BASE_URL"],
                "REWARDKIT_JUDGE": self.config.role("judge").options.get("judge", "anthropic/" + self.config.role("judge").model),
                "REWARDKIT_MODEL": self.config.role("judge").model}},
        }
        model_env["TRAJEVO_JUDGE_KEY"] = judge_env["ANTHROPIC_API_KEY"]
        control = self.store.layout.jobs / f"{job_id}.json"
        write_json(control, payload)
        logs = self.store.layout.job_logs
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
                              log=logs / f"{job_id}.resume.log", **paid)
                elif self.retry_failed:
                    # Its executor died mid-trial (stopped or killed); continuing authorizes buying it again.
                    self._archive(directory, job_id)
        if not directory.exists():
            self._may_buy("job")
            await run(self.config.harbor.command + ["run", "--config", str(control), "--yes"],
                      log=logs / f"{job_id}.log", **paid)
        paths = sorted(p.parent for p in directory.glob("*/result.json"))
        if not (directory / "result.json").exists() or len(paths) != 1:
            raise RuntimeError(f"incomplete Harbor job: {directory}; no implicit second paid attempt "
                               "(continuing the run retries it)")
        result = read_trial(paths[0])
        kind = (result.get("exception") or {}).get("exception_type", "")
        if self.retry_failed and not result["graded"] and kind and not any(x in kind for x in ("Verifier", "Reward")):
            # Explicit operator resume authorizes a new attempt after a definite infrastructure error.
            # Keep the native evidence that Harbor's error filter removes.
            history = self.store.layout.failed_trials / job_id / str(time.time_ns())
            shutil.copytree(paths[0], history)
            self._may_buy("job")
            await run(self.config.harbor.command + ["jobs", "resume", "-p", str(directory), "-f", kind],
                      log=logs / f"{job_id}.resume.log", **paid)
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
                      log=logs / regrade_config.with_suffix(".log").name, **{**paid, "pid_file": regrade_config.with_suffix(".pid.json")})
            trials = list((root / regrade_name).glob("*/result.json"))
            if len(trials) != 1:
                raise RuntimeError("native regrade did not produce one result")
            result = read_trial(trials[0].parent)
        base = f"http://127.0.0.1:{self.store.data['services']['gateway']['port']}"
        if not await wait_drained(base, job_id):
            return {**result, "graded": False, "problem": "model recording is still in flight"}
        native = read_json(directory / "result.json")
        elapsed = (datetime.fromisoformat(native["finished_at"]) - datetime.fromisoformat(native["started_at"])).total_seconds() if native.get("finished_at") and native.get("started_at") else time.monotonic() - started
        result.update(log=str(self.store.layout.trial_calls / f"{job_id}.jsonl"),
                      elapsed_s=round(elapsed, 3), job=str(directory))
        log = Path(result["log"])
        if log.is_file():
            result["record_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
        write_json(root / f"{name}.json", result)
        return result
