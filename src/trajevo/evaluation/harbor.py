"""Containerised task evaluation backed by `ascendc_sandbox` + `polar.runtime` (`ProRL-Agent-Server`).

Harbor CLI has been completely removed on this branch: `Harbor` (kept under the same class name so
`submit.py`, `cli.py`, and existing callers need zero churn) now delegates every containerised
evaluation job (`nop`, `oracle`, `solver-001`, …) directly to the standalone `ascendc_sandbox`
package, which runs on `polar.runtime` (`remote_ssh` for REST+SSH NPU sandboxes and `docker` for
local containers). SFT data production (TrajEvo) and RL rollouts therefore execute inside the
exact same sandbox implementation.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import tomllib

import yaml

# Allow importing `ascendc_sandbox` and `polar.runtime` directly from the repo checkout / submodule
# even before `pip install -e` is run.
_REPO_ROOT = Path(__file__).resolve().parents[3]
for _extra in (
    _REPO_ROOT / "packages/ascendc-sandbox/src",
    _REPO_ROOT / "third_party/ProRL-Agent-Server/src",
):
    if _extra.is_dir() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from ascendc_sandbox import (
    EpisodeResult,
    KernelSandbox,
    ModelEndpoint,
    RuntimeConfig,
    lint_task_package,
)
from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.state import Store
from trajevo.data.gateway import wait_drained

AGENT_FAILURES = {"AgentTimeoutError", "AgentSafetyRefusalError", "NonZeroAgentExitCodeError"}
JUDGE_ERROR = (
    "reward-details.json reports an error: `error`/`errors` keys mean the grader itself failed; "
    "record why an output is wrong or missing under another key, e.g. `reason`"
)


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
    """TrajEvo policy beyond static task linting: references, approved images (the configured ones
    and the run's own base images) and host isolation. `reference` is false for a problem imported
    from a benchmark, which has no reference solution to require and never claims to."""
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


def _sandbox_enabled(sandbox) -> bool:
    return bool(
        sandbox.url
        or (sandbox.rest_api or {}).get("base_url")
        or ((sandbox.fast_init or {}).get("enabled") and (sandbox.fast_init or {}).get("containers"))
    )


def _parse_extra_ssh_options(options: list[str]) -> list[str]:
    extra: list[str] = []
    idx = 0
    while idx < len(options):
        tok = options[idx]
        if tok == "-o" and idx + 1 < len(options):
            extra.append(options[idx + 1])
            idx += 2
        elif tok.startswith("-o") and len(tok) > 2:
            extra.append(tok[2:])
            idx += 1
        else:
            extra.append(tok)
            idx += 1
    return extra


def build_runtime_config(config: Config) -> RuntimeConfig:
    """Translate TrajEvo's `config.kernel` into an `ascendc_sandbox.RuntimeConfig` backed by
    `polar.runtime` (`remote_ssh` when a remote sandbox/pool is configured, else `docker`)."""
    sandbox = config.kernel.sandbox
    skills = Path(config.kernel.skills_dir or str(ASSETS / "kernel/cannbot/skills.tar.gz")).expanduser()

    if not _sandbox_enabled(sandbox):
        return RuntimeConfig(
            backend="docker",
            image=sandbox.image,
            workdir=sandbox.workdir,
            logs_dir=sandbox.logs_dir,
            install_commands=tuple(sandbox.install),
            skills_source=skills if skills.exists() else None,
            prepare_timeout_sec=max(sandbox.timeout_s, 180.0),
        )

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

    extra_ssh_opts = _parse_extra_ssh_options(list(sandbox.ssh_options))
    ssh_cfg: dict = {
        "user": sandbox.ssh_user,
        "server_alive_interval_sec": sandbox.ssh_keepalive_interval_s,
        "server_alive_count_max": sandbox.ssh_keepalive_count_max,
        "ssh_retry_attempts": sandbox.ssh_retries,
        "ssh_retry_backoff_sec": sandbox.ssh_retry_delay_s,
        "reverse_tunnel_enabled": sandbox.reverse_tunnel_enabled,
        "tunnel_remote_port": sandbox.tunnel_remote_port,
        "exec_detached": True,
        **({"session_dir": sandbox.remote_session_dir} if sandbox.remote_session_dir else {}),
        **({"extra_ssh_options": extra_ssh_opts} if extra_ssh_opts else {}),
        **dict(sandbox.ssh or {}),
    }
    if sandbox.key and not ssh_cfg.get("pem_path"):
        ssh_cfg["pem_path"] = str(Path(sandbox.key).expanduser())

    return RuntimeConfig(
        backend="remote_ssh",
        image=sandbox.image,
        workdir=sandbox.workdir,
        logs_dir=sandbox.logs_dir,
        rest_api=rest_api,
        ssh=ssh_cfg,
        fast_init=dict(sandbox.fast_init or {}),
        gateway_url=sandbox.gateway_url,
        install_commands=tuple(sandbox.install),
        skills_source=skills if skills.exists() else None,
        prepare_timeout_sec=max(sandbox.timeout_s, 180.0),
    )


def read_trial(path: Path) -> dict:
    """Interpret a trial directory's `result.json` + `verifier/reward-details.json`."""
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


def _episode_to_trial_dict(episode: EpisodeResult, trial_dir: Path) -> dict:
    """Persist standard `result.json` under `trial_dir` and return TrajEvo's verdict dict."""
    exc_info = (
        {"exception_type": episode.exception_type, "message": episode.exception_message or episode.verify.reason}
        if episode.exception_type
        else None
    )
    payload: dict = {
        "session_id": episode.session_id,
        "task_name": episode.task_name,
        "mode": episode.mode,
        "elapsed_s": episode.elapsed_sec,
        "exception_info": exc_info,
        "agent": {
            "return_code": episode.agent.return_code,
            "timed_out": episode.agent.timed_out,
            "elapsed_s": episode.agent.elapsed_sec,
            "artifacts_dir": str(episode.agent.artifacts_dir) if episode.agent.artifacts_dir else None,
            "collected_files": list(episode.agent.collected_files),
            "collect_error": episode.agent.collect_error or None,
            "claude_sessions": [str(p) for p in episode.agent.claude_sessions],
        },
        "verifier_result": {
            "rewards": episode.verify.rewards,
            "graded": episode.verify.graded,
            "passed": episode.verify.passed,
            "score": episode.verify.score,
            "infra_error": episode.verify.infra_error,
            "reason": episode.verify.reason,
            "performance": episode.verify.performance,
        },
    }
    write_json(trial_dir / "result.json", payload)

    artifact_meta: dict = {}
    if episode.agent.artifacts_dir is not None:
        artifact_meta["artifacts"] = str(episode.agent.artifacts_dir)
    if episode.agent.collected_files:
        artifact_meta["collected_files"] = list(episode.agent.collected_files)
    if episode.agent.collect_error:
        artifact_meta["collect_error"] = episode.agent.collect_error

    if episode.exception_type and episode.exception_type not in AGENT_FAILURES:
        return {
            "trial": str(trial_dir),
            "exception": exc_info,
            "graded": False,
            "passed": False,
            "score": None,
            "problem": episode.exception_message or episode.verify.reason,
            **artifact_meta,
        }
    if episode.exception_type in AGENT_FAILURES and not episode.verify.graded:
        return {
            "trial": str(trial_dir),
            "exception": exc_info,
            "graded": True,
            "passed": False,
            "score": 0.0,
            **artifact_meta,
        }
    if not episode.verify.graded:
        return {
            "trial": str(trial_dir),
            "exception": exc_info,
            "graded": False,
            "passed": False,
            "score": None,
            "problem": episode.verify.reason or "verifier did not grade the attempt",
            **artifact_meta,
        }
    out: dict = {
        "trial": str(trial_dir),
        "exception": None,
        "graded": True,
        "passed": episode.verify.passed,
        "score": episode.verify.score,
        "rewards": episode.verify.rewards,
        **artifact_meta,
    }
    if episode.verify.performance is not None:
        out["performance"] = episode.verify.performance
    return out


class Harbor:
    """Polar-backed task evaluation runner (drop-in replacement for the removed Harbor CLI)."""

    def __init__(self, store: Store, config: Config, deployment: Deployment):
        self.store, self.config, self.deployment = store, config, deployment
        self.retry_failed = False

    def environment_kind(self) -> str:
        return "polar:remote_ssh" if _sandbox_enabled(self.config.kernel.sandbox) else "polar:docker"

    async def preflight(self) -> None:
        """Verify `polar.runtime` from the `ProRL-Agent-Server` submodule is importable."""
        if getattr(self, "checked_version", False):
            return
        try:
            import polar.runtime  # noqa: F401
        except ImportError as exc:
            raise ConfigError(
                "polar.runtime is unavailable; initialize submodule third_party/ProRL-Agent-Server "
                "(git submodule update --init --recursive)"
            ) from exc
        self.checked_version = True

    async def lint(self, task: Path) -> list[str]:
        """Static task validation (replaces external `harbor lint`)."""
        return lint_task_package(task)

    def solver_env(self) -> dict[str, str]:
        role = self.config.role("solver")
        window = (
            {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(self.config.export.max_tokens)}
            if role.harness == "claude-code"
            else {}
        )
        return {**window, **role.options.get("env", {})}

    def model_endpoint(self, role_name: str, log_id: str) -> ModelEndpoint:
        role = self.config.role(role_name)
        env = self.deployment.model_env(role_name, log_id, local=_sandbox_enabled(self.config.kernel.sandbox))
        anthropic = role.harness == "claude-code"
        key_var = "ANTHROPIC_API_KEY" if anthropic else "OPENAI_API_KEY"
        base_var = "ANTHROPIC_BASE_URL" if anthropic else "OPENAI_BASE_URL"
        extra_env = self.solver_env() if role_name == "solver" else dict(role.options.get("env", {}))
        return ModelEndpoint(
            model_name=role.model or self.config.model,
            base_url=env[base_var],
            api_key=env[key_var],
            api_format="anthropic_messages" if anthropic else "openai_responses",
            harness=role.harness,
            env=extra_env,
        )

    def _may_buy(self, what: str) -> None:
        if self.store.layout.stop.exists():
            raise RuntimeError(f"production stop requested; no new Polar {what} started")

    def _make_sandbox(self) -> KernelSandbox:
        return KernelSandbox(build_runtime_config(self.config))

    async def job(self, key: str, task: Path, name: str, root: Path | None = None) -> dict:
        """Run one task episode (`nop`, `oracle`, or `solver-NNN`) through `ascendc_sandbox` +
        `polar.runtime` without invoking Harbor CLI. Finished jobs are reused without re-buying."""
        job_id = f"{key}-{name}"
        root = root or self.store.layout.evaluations / key
        directory = root / name
        saved = root / f"{name}.json"

        # Reuse an already-completed job result instead of paying for a second attempt.
        if saved.is_file():
            existing = read_json(saved)
            if existing.get("graded") or not self.retry_failed:
                return existing

        self._may_buy("job")
        mode = name if name in ("oracle", "nop") else "agent"
        endpoint = self.model_endpoint("solver", job_id) if mode == "agent" else None
        judge_env = self.deployment.model_env("judge", job_id + "-judge", local=_sandbox_enabled(self.config.kernel.sandbox))
        judge_model = self.config.role("judge").model or self.config.model
        verifier_env = {
            "LITELLM_DROP_PARAMS": "true",
            **{str(k): str(v) for k, v in self.config.role("judge").options.get("env", {}).items()},
            "ANTHROPIC_BASE_URL": judge_env["ANTHROPIC_BASE_URL"],
            "ANTHROPIC_API_KEY": judge_env["ANTHROPIC_API_KEY"],
            "OPENAI_BASE_URL": judge_env["OPENAI_BASE_URL"],
            "OPENAI_API_KEY": judge_env["OPENAI_API_KEY"],
            "REWARDKIT_JUDGE": self.config.role("judge").options.get("judge", "anthropic/" + judge_model),
            "REWARDKIT_MODEL": judge_model,
            # Always propagate the live configured speedup gate (`kernel.min_speedup` / warmup / iters)
            # so editing `local.yaml` takes effect immediately even on already-packaged tasks.
            "TRAJEVO_MIN_SPEEDUP": str(self.config.kernel.min_speedup),
            "TRAJEVO_BENCH_WARMUP": str(self.config.kernel.bench_warmup),
            "TRAJEVO_BENCH_ITERS": str(self.config.kernel.bench_iters),
        }

        sandbox = self._make_sandbox()
        started = time.monotonic()
        episode = await sandbox.run_episode(
            task,
            session_id=job_id,
            work_dir=directory,
            mode=mode,
            model=endpoint,
            verifier_env=verifier_env,
        )
        result = _episode_to_trial_dict(episode, directory)

        # If the verifier hit an infrastructure error (`exit 2`), re-verify the already-collected
        # artifacts up to `harbor.retries` times without re-running the paid agent.
        if (
            not result["graded"]
            and episode.verify.infra_error
            and episode.agent.artifacts_dir is not None
            and episode.agent.artifacts_dir.is_dir()
        ):
            for retry_idx in range(1, max(self.config.harbor.retries, 0) + 1):
                self._may_buy("regrade")
                from ascendc_sandbox import load_task_package
                task_pkg = load_task_package(task)
                re_verify = await sandbox.verify(
                    task_pkg,
                    episode.agent.artifacts_dir,
                    session_id=f"{job_id}-regrade-{retry_idx:03}",
                    work_dir=root / f"{name}-regrade-{retry_idx:03}",
                    verifier_env=verifier_env,
                )
                episode.verify = re_verify
                result = _episode_to_trial_dict(episode, directory)
                if result["graded"]:
                    break

        gateway_port = self.deployment.gateway_port(reload_if_missing=True)
        if gateway_port and mode == "agent":
            base = f"http://127.0.0.1:{gateway_port}"
            if not await wait_drained(base, job_id):
                return {**result, "graded": False, "problem": "model recording is still in flight"}

        elapsed = episode.elapsed_sec or round(time.monotonic() - started, 3)
        result.update(
            log=str(self.store.layout.trial_calls / f"{job_id}.jsonl"),
            elapsed_s=elapsed,
            job=str(directory),
        )
        log = Path(result["log"])
        if log.is_file():
            result["record_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
        write_json(saved, result)
        return result
