"""Core `KernelSandbox` runner backed entirely by `polar.runtime` (`ProRL-Agent-Server`).

Provides a single unified execution engine for both SFT data production (TrajEvo) and RL rollouts
(vime / Polar), completely replacing Harbor:

1. `start_env()`         — starts a `polar.runtime` container (`remote_ssh` or `docker`, supporting
                           async REST lifecycle, SSH disconnect recovery, reverse tunnel watchdog,
                           and `fast_init` reusable container pool), empties workspace, runs install
                           commands, uploads `environment/`, and provisions `.cannbot/skills/`.
2. `run_agent()`         — executes the solver agent (`claude -p ...` or `codex exec ...`), `nop`,
                           or `oracle` (`solution/solve.sh`) via Polar's detached `exec()`.
3. `collect_artifacts()` — stages pure kernel sources (excluding build/dist/*.so/*.whl) and pulls
                           both artifacts and native Claude Code session logs from the container.
4. `verify()`            — starts a clean, separate verifier container (or distinct pool slot),
                           uploads `tests/` + collected pure sources, runs `tests/test.sh`
                           (`verify.py` + `measure.py`), and returns structured `VerifyResult`
                           (binary `passed` + rich `performance` / `details` for RL reward shaping).
5. `run_episode()`       — orchestrates steps 1–4 end-to-end with guaranteed container teardown.
"""
from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import logging
import math
from pathlib import Path
import shlex
import sys
import tempfile
import time
from typing import Any
from urllib.parse import urlparse

from ascendc_sandbox.models import (
    AgentRunResult,
    EpisodeResult,
    ModelEndpoint,
    RuntimeConfig,
    TaskPackage,
    VerifyResult,
)
from ascendc_sandbox.skills import pack_skills_directory
from ascendc_sandbox.task import load_task_package

logger = logging.getLogger(__name__)


def ensure_polar_importable(extra_root: Path | None = None) -> None:
    """Ensure `polar.runtime` from the `third_party/ProRL-Agent-Server` submodule is on `sys.path`
    when `polar` is not already pip-installed."""
    try:
        import polar.runtime  # noqa: F401
        return
    except ImportError:
        pass
    candidates: list[Path] = []
    if extra_root is not None:
        candidates.append(extra_root / "third_party/ProRL-Agent-Server/src")
        candidates.append(extra_root / "src")
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "third_party/ProRL-Agent-Server/src"
        if candidate.is_dir():
            candidates.append(candidate)
            break
    for path in candidates:
        if path.is_dir() and str(path) not in sys.path:
            sys.path.insert(0, str(path))
            break


def _shell_path(path: str) -> str:
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return f'"$HOME"/{shlex.quote(path[2:])}'
    return shlex.quote(path)


def _judge_error(value: object) -> bool:
    if isinstance(value, dict):
        return any(bool(v) if k in ("error", "errors") else _judge_error(v) for k, v in value.items())
    return any(_judge_error(v) for v in value) if isinstance(value, list) else False


class KernelSandbox:
    """Standalone Ascend C kernel sampling & verification sandbox backed by `polar.runtime`."""

    def __init__(self, runtime_config: RuntimeConfig) -> None:
        self.runtime_config = runtime_config

    @property
    def logs_dir(self) -> str:
        """Writable scratch root for artifacts, verifier outputs, and uploaded test harness."""
        return (self.runtime_config.logs_dir or "/logs").rstrip("/")

    def _create_polar_runtime(
        self,
        *,
        image: str,
        session_id: str,
        session_dir: Path,
        gateway_url_override: str | None = None,
    ):
        ensure_polar_importable()
        from polar.runtime import RuntimeSpec, create_runtime

        resolved_image = image or self.runtime_config.image
        if not resolved_image:
            raise ValueError("container image is required (in TaskPackage or RuntimeConfig.image)")
        spec = RuntimeSpec(
            backend=self.runtime_config.backend,
            image=resolved_image,
            workdir=self.runtime_config.workdir,
            kwargs=self.runtime_config.to_polar_kwargs(gateway_url_override=gateway_url_override),
        )
        return create_runtime(spec, session_id=session_id, session_dir=session_dir)

    # --- Step 1: container startup & workspace initialization --------------------------------

    async def start_env(
        self,
        task: TaskPackage,
        *,
        session_id: str,
        session_dir: Path,
        role: str = "agent",  # "agent" | "verifier"
        gateway_url_override: str | None = None,
    ) -> tuple[Any, str]:
        """Start a Polar runtime container, clean workspace, run optional install commands, and
        upload either `environment/` + `.cannbot/skills/` (for `agent`) or keep clean (for
        `verifier`). Returns `(runtime, resolved_workdir)`."""
        image = task.verifier_image if role == "verifier" else task.docker_image
        runtime = self._create_polar_runtime(
            image=image,
            session_id=session_id,
            session_dir=session_dir,
            gateway_url_override=gateway_url_override,
        )
        await runtime.start()
        try:
            workdir = await self._prepare_workspace(runtime, run_install=(role == "agent"))
            if role == "agent":
                if task.environment_dir.is_dir():
                    await runtime.upload_dir(str(task.environment_dir), workdir)
                await self._install_skills(runtime, workdir)
            return runtime, workdir
        except BaseException:
            with suppress(Exception):
                await runtime.stop()
            raise

    async def _prepare_workspace(self, runtime: Any, *, run_install: bool) -> str:
        raw = self.runtime_config.workdir
        where = _shell_path(raw)
        logs = _shell_path(self.logs_dir)
        timeout = self.runtime_config.prepare_timeout_sec
        res = await runtime.exec(
            f"rm -rf {where} {logs}/artifacts {logs}/verifier && "
            f"mkdir -p {where} {logs}/artifacts {logs}/verifier && cd {where} && pwd",
            cwd="/",
            timeout_sec=timeout,
        )
        if res.return_code != 0:
            raise RuntimeError(
                f"workspace could not be emptied (rc={res.return_code}): {(res.stderr or res.stdout or '')[-500:]}"
            )
        lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
        resolved = lines[-1] if lines else raw

        if run_install:
            for command in self.runtime_config.install_commands:
                if not command.strip():
                    continue
                step = await runtime.exec(command, cwd=resolved, timeout_sec=timeout)
                if step.return_code != 0:
                    raise RuntimeError(
                        f"environment install command failed ({command}): "
                        f"{(step.stderr or step.stdout or '')[-500:]}"
                    )
        return resolved

    async def _install_skills(self, runtime: Any, workdir: str) -> None:
        source = self.runtime_config.skills_source
        if source is None:
            return
        source_path = Path(source).expanduser()
        if not source_path.exists():
            raise FileNotFoundError(f"configured skills source does not exist: {source_path}")
        payload = await asyncio.to_thread(
            source_path.read_bytes if source_path.is_file() else lambda: pack_skills_directory(source_path)
        )
        remote_tar = f"{workdir.rstrip('/')}/.cannbot-skills.tar.gz"
        with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
            tmp.write(payload)
            tmp_path = Path(tmp.name)
        try:
            await runtime.upload_file(str(tmp_path), remote_tar)
        finally:
            tmp_path.unlink(missing_ok=True)

        where = _shell_path(workdir)
        q_tar = shlex.quote(remote_tar)
        script = (
            f"set -e; cd {where}; "
            "rm -rf .cannbot-bundle .claude/skills \"$HOME/.claude/skills\"; "
            "mkdir -p .cannbot-bundle .claude/skills; "
            f"tar -xzf {q_tar} -C .cannbot-bundle; rm -f {q_tar}; "
            "if [ -d .cannbot-bundle/archive_tasks ]; then rm -rf archive_tasks && mv .cannbot-bundle/archive_tasks archive_tasks; fi; "
            "for grp in .cannbot-bundle/skills .cannbot-bundle/ops .cannbot-bundle/community/ops .cannbot-bundle/local; do "
            "  if [ -d \"$grp\" ]; then "
            "    for s in \"$grp\"/*; do "
            "      [ -d \"$s\" ] || continue; "
            "      name=$(basename \"$s\"); "
            "      rm -rf \".claude/skills/$name\" && mv \"$s\" \".claude/skills/$name\"; "
            "    done; "
            "  fi; "
            "done; "
            "find .claude/skills -type f -name '*.sh' -exec chmod +x {} + 2>/dev/null || true; "
            "rm -rf .cannbot-bundle"
        )
        res = await runtime.exec(script, cwd=workdir, timeout_sec=self.runtime_config.prepare_timeout_sec)
        if res.return_code != 0:
            raise RuntimeError(
                f"cannot provision .claude/skills (rc={res.return_code}): {(res.stderr or res.stdout or '')[-500:]}"
            )

    # --- Step 2: run agent / nop / oracle ----------------------------------------------------

    def _build_agent_command(
        self,
        endpoint: ModelEndpoint,
        instruction_remote_path: str,
        *,
        runtime: Any,
        instruction_bytes: int | None = None,
    ) -> tuple[str, dict[str, str]]:
        """Build the in-container CLI command and environment variables for `claude-code` or
        `codex`. Honours `runtime.gateway_url_override` when SSH reverse tunneling is active."""
        override = getattr(runtime, "gateway_url_override", None)
        if override:
            # The reverse tunnel rewrites only host:port; TrajEvo's gateway routes on
            # `/r/{run_id}/{kind}/{endpoint}`, so preserve the endpoint's URL path prefix.
            effective_base = override.rstrip("/") + urlparse(endpoint.base_url).path
        else:
            effective_base = endpoint.base_url
        env: dict[str, str] = {str(k): str(v) for k, v in endpoint.env.items()}
        q_prompt = shlex.quote(instruction_remote_path)

        if endpoint.harness == "claude-code":
            env["ANTHROPIC_BASE_URL"] = effective_base
            if endpoint.api_key:
                env["ANTHROPIC_API_KEY"] = endpoint.api_key
            env.setdefault("ANTHROPIC_MODEL", endpoint.model_name)
            env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
            env.setdefault("DISABLE_TELEMETRY", "1")
            # Linux caps a single argv string at MAX_ARG_STRLEN (128KiB). The large level4
            # one-shot briefs can exceed that; point Claude at the uploaded prompt file instead
            # of expanding it into the command line.
            if instruction_bytes is not None and instruction_bytes > 120_000:
                prompt_arg = shlex.quote(
                    f"请先读取并严格执行 {instruction_remote_path} 中的完整任务说明，然后按要求完成算子实现。"
                )
            else:
                prompt_arg = f'"$(cat {q_prompt})"'
            cmd = (
                f'claude -p {prompt_arg} '
                f"--model {shlex.quote(endpoint.model_name)} "
                "--dangerously-skip-permissions --output-format stream-json --verbose"
            )
            return cmd, env

        if endpoint.harness == "codex":
            env["OPENAI_BASE_URL"] = effective_base
            if endpoint.api_key:
                env["OPENAI_API_KEY"] = endpoint.api_key
            cmd = (
                f'codex exec --dangerously-bypass-approvals-and-sandbox '
                f'--model {shlex.quote(endpoint.model_name)} "$(cat {q_prompt})"'
            )
            return cmd, env

        raise ValueError(f"unsupported agent harness: {endpoint.harness!r}")

    async def run_agent(
        self,
        runtime: Any,
        workdir: str,
        task: TaskPackage,
        *,
        mode: str = "agent",  # "agent" | "nop" | "oracle"
        model: ModelEndpoint | None = None,
        timeout_sec: float | None = None,
    ) -> AgentRunResult:
        """Execute `nop`, `oracle` (`solution/solve.sh`), or the coding agent inside `runtime`."""
        started = time.monotonic()
        effective_timeout = float(timeout_sec if timeout_sec is not None else task.agent_timeout_sec)

        if mode == "nop":
            return AgentRunResult(mode="nop", return_code=0, elapsed_sec=round(time.monotonic() - started, 3))

        if mode == "oracle":
            if task.solution_dir is None or not (task.solution_dir / "solve.sh").is_file():
                return AgentRunResult(
                    mode="oracle", return_code=1,
                    error="task has no solution/solve.sh for oracle execution",
                    elapsed_sec=round(time.monotonic() - started, 3),
                )
            remote_sol = f"{workdir.rstrip('/')}/.trajevo_solution"
            await runtime.upload_dir(str(task.solution_dir), remote_sol)
            res = await runtime.exec(
                f"chmod +x {shlex.quote(remote_sol)}/solve.sh && bash {shlex.quote(remote_sol)}/solve.sh",
                cwd=workdir,
                timeout_sec=effective_timeout,
            )
            return AgentRunResult(
                mode="oracle",
                return_code=res.return_code,
                stdout=res.stdout or "",
                stderr=res.stderr or "",
                timed_out=(res.return_code == -1),
                elapsed_sec=round(time.monotonic() - started, 3),
            )

        if model is None:
            raise ValueError("model endpoint is required when mode='agent'")

        remote_prompt = f"{workdir.rstrip('/')}/.trajevo_instruction.md"
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
            tmp.write(task.instruction)
            tmp_prompt = Path(tmp.name)
        try:
            await runtime.upload_file(str(tmp_prompt), remote_prompt)
        finally:
            tmp_prompt.unlink(missing_ok=True)

        cmd, env = self._build_agent_command(
            model, remote_prompt, runtime=runtime,
            instruction_bytes=len(task.instruction.encode("utf-8")),
        )
        res = await runtime.exec(cmd, cwd=workdir, env=env, timeout_sec=effective_timeout)
        with suppress(Exception):
            await runtime.exec(f"rm -f {shlex.quote(remote_prompt)}", cwd=workdir, timeout_sec=30.0)
        return AgentRunResult(
            mode="agent",
            return_code=res.return_code,
            stdout=res.stdout or "",
            stderr=res.stderr or "",
            timed_out=(res.return_code == -1),
            elapsed_sec=round(time.monotonic() - started, 3),
        )

    # --- Step 3: collect pure sources & native agent transcripts -----------------------------

    async def collect_artifacts(
        self,
        runtime: Any,
        workdir: str,
        task: TaskPackage,
        dest_dir: Path,
    ) -> tuple[Path, Path, list[Path], list[str], str]:
        """Run the task's `verifier.collect` commands inside the agent container to stage pure
        sources (+ `performance.json`) into `<logs_dir>/artifacts`, download them to
        `dest_dir/artifacts/`, and pull any native Claude Code `~/.claude/projects/**/*.jsonl`
        transcripts to `dest_dir/agent_logs/`.

        Returns `(artifacts_local, agent_logs_local, claude_sessions, collected_files, collect_error)`.
        """
        artifacts_local = dest_dir / "artifacts"
        agent_logs_local = dest_dir / "agent_logs"
        artifacts_local.mkdir(parents=True, exist_ok=True)
        agent_logs_local.mkdir(parents=True, exist_ok=True)

        artifacts_remote = f"{self.logs_dir}/artifacts"
        q_art = shlex.quote(artifacts_remote)
        collect_errors: list[str] = []

        if task.collect_commands:
            for command, timeout_s in task.collect_commands:
                # Re-point any legacy `/logs/artifacts` references in older task.toml files to the
                # writable `logs_dir` and also expose `TRAJEVO_ARTIFACTS` to modern collect scripts.
                effective_cmd = command.replace("/logs/artifacts", artifacts_remote) if artifacts_remote != "/logs/artifacts" else command
                res = await runtime.exec(
                    effective_cmd,
                    cwd=workdir,
                    env={"TRAJEVO_ARTIFACTS": artifacts_remote},
                    timeout_sec=timeout_s,
                )
                if res.return_code != 0:
                    collect_errors.append(
                        f"collect command exited {res.return_code}: {(res.stderr or res.stdout or '')[-300:]}"
                    )
        else:
            op = shlex.quote(task.name)
            default_collect = (
                f"ART={q_art}; mkdir -p \"$ART\" && "
                f"FOUND=''; "
                f"for d in {op} . */{op} *; do "
                'if [ -d "$d" ] && [ -f "$d/model_new_ascendc.py" ] && [ -d "$d/kernel" ]; then '
                'FOUND="$d"; break; fi; done; '
                'if [ -n "$FOUND" ]; then '
                'cp -f "$FOUND/model_new_ascendc.py" "$ART/model_new_ascendc.py" && '
                'rm -rf "$ART/kernel" && mkdir -p "$ART/kernel" && '
                'tar -h --exclude=build --exclude=dist --exclude="*.so" --exclude="*.whl" --exclude="*.egg-info" '
                '-cf - -C "$FOUND/kernel" . | tar -xf - -C "$ART/kernel" && '
                'if [ -f "$FOUND/performance.json" ]; then cp -f "$FOUND/performance.json" "$ART/performance.json"; fi; '
                'fi'
            )
            res = await runtime.exec(default_collect, cwd=workdir, timeout_sec=60.0)
            if res.return_code != 0:
                collect_errors.append(
                    f"default collect exited {res.return_code}: {(res.stderr or res.stdout or '')[-300:]}"
                )

        # Strip any residual symlinks inside the staged remote directory before `download_dir()`
        # so Windows hosts without SeCreateSymbolicLinkPrivilege never hit `WinError 1314`.
        with suppress(Exception):
            await runtime.exec(f"find {q_art} -type l -delete 2>/dev/null || true", cwd=workdir, timeout_sec=30.0)

        try:
            await runtime.download_dir(artifacts_remote, str(artifacts_local))
        except Exception as exc:
            collect_errors.append(f"download {artifacts_remote} failed: {type(exc).__name__}: {exc}")
            logger.warning("Failed to download artifacts from %s: %s", artifacts_remote, exc)

        collected_files = sorted(
            p.relative_to(artifacts_local).as_posix()
            for p in artifacts_local.rglob("*")
            if p.is_file()
        )

        # Pull native Claude Code session transcripts (supplementary trajectory for RL/debugging).
        claude_sessions: list[Path] = []
        tmp_logs = f"{self.logs_dir}/agent_logs_stage"
        q_tmp = shlex.quote(tmp_logs)
        stage_logs = (
            f"rm -rf {q_tmp} && mkdir -p {q_tmp} && "
            'if [ -d "$HOME/.claude/projects" ]; then '
            f'find "$HOME/.claude/projects" -name "*.jsonl" -exec cp -L --parents {{}} {q_tmp}/ \\; 2>/dev/null || '
            f'find "$HOME/.claude/projects" -name "*.jsonl" -exec cp -L {{}} {q_tmp}/ \\; 2>/dev/null || true; '
            "fi; "
            f"find {q_tmp} -type l -delete 2>/dev/null || true"
        )
        with suppress(Exception):
            await runtime.exec(stage_logs, cwd=workdir, timeout_sec=60.0)
            await runtime.download_dir(tmp_logs, str(agent_logs_local))
            claude_sessions = sorted(agent_logs_local.rglob("*.jsonl"))

        return artifacts_local, agent_logs_local, claude_sessions, collected_files, "; ".join(collect_errors)

    # --- Step 4: independent clean-container verification ------------------------------------

    @staticmethod
    def parse_verifier_outputs(
        verifier_dir: Path,
        *,
        return_code: int,
        stdout: str,
        stderr: str,
        elapsed_sec: float,
    ) -> VerifyResult:
        """Interpret `/logs/verifier/reward.json` & `reward-details.json` with strict separation
        between task failure (exit 0 + reward 0) and infrastructure error (exit 2 / no reward)."""
        if return_code == 2:
            return VerifyResult(
                graded=False, passed=False, score=0.0, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason=(stderr or stdout).strip()[-1000:] or "verifier exited 2 (infrastructure error)",
            )
        if return_code == -1:
            return VerifyResult(
                graded=False, passed=False, score=0.0, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason="verifier timed out",
            )

        reward_path = verifier_dir / "reward.json"
        details_path = verifier_dir / "reward-details.json"
        details: dict[str, Any] = {}
        if details_path.is_file():
            try:
                loaded_details = json.loads(details_path.read_text(encoding="utf-8"))
                if isinstance(loaded_details, dict):
                    details = loaded_details
            except ValueError:
                pass
        if details and _judge_error(details):
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details,
                performance=details.get("performance"), infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason="reward-details.json reports a grader error",
            )

        if not reward_path.is_file():
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason=f"verifier produced no reward.json (rc={return_code})",
            )
        try:
            rewards = json.loads(reward_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason=f"reward.json is not readable JSON: {exc}",
            )
        if (
            not isinstance(rewards, dict)
            or not rewards
            or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in rewards.values()
            )
        ):
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason="missing or invalid numeric rewards in reward.json",
            )

        strict = rewards.get("task_completed_correctly")
        if strict is not None and strict not in (0, 1):
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason="task_completed_correctly must be binary (0 or 1)",
            )
        passed = strict == 1 if strict is not None else all(v == 1 for v in rewards.values())
        score = float(rewards.get("partial_credit", rewards.get("reward", int(passed))))
        if not 0.0 <= score <= 1.0:
            return VerifyResult(
                graded=False, passed=False, score=0.0, details=details, infra_error=True,
                return_code=return_code, stdout=stdout, stderr=stderr, elapsed_sec=elapsed_sec,
                reason=f"partial score {score} outside [0, 1]",
            )
        return VerifyResult(
            graded=True,
            passed=passed,
            score=score,
            rewards={k: float(v) for k, v in rewards.items()},
            details=details,
            performance=details.get("performance") if isinstance(details.get("performance"), dict) else None,
            reason=str(details.get("reason") or ""),
            infra_error=False,
            return_code=return_code,
            stdout=stdout,
            stderr=stderr,
            elapsed_sec=elapsed_sec,
        )

    async def verify(
        self,
        task: TaskPackage,
        artifacts_dir: Path,
        *,
        session_id: str,
        work_dir: Path,
        verifier_env: dict[str, str] | None = None,
        existing_runtime: Any | None = None,
        existing_workdir: str | None = None,
    ) -> VerifyResult:
        """Run `tests/test.sh` inside a clean, separate verifier container (or `existing_runtime`
        when `separate_verifier` is False), returning a structured `VerifyResult`."""
        started = time.monotonic()
        verifier_local = work_dir / "verifier"
        verifier_local.mkdir(parents=True, exist_ok=True)

        owns_runtime = existing_runtime is None
        runtime = existing_runtime
        workdir = existing_workdir
        if owns_runtime:
            runtime, workdir = await self.start_env(
                task,
                session_id=f"{session_id}-eval",
                session_dir=work_dir / "polar_eval",
                role="verifier",
            )
        try:
            assert runtime is not None and workdir is not None
            tests_dir = f"{self.logs_dir}/tests"
            artifacts_remote = f"{self.logs_dir}/artifacts"
            verifier_remote = f"{self.logs_dir}/verifier"
            await runtime.exec(
                f"rm -rf {shlex.quote(tests_dir)} {shlex.quote(verifier_remote)} {shlex.quote(artifacts_remote)} && "
                f"mkdir -p {shlex.quote(tests_dir)} {shlex.quote(verifier_remote)} {shlex.quote(artifacts_remote)}",
                cwd="/",
                timeout_sec=60.0,
            )
            await runtime.upload_dir(str(task.tests_dir), tests_dir)
            if artifacts_dir.is_dir() and any(artifacts_dir.iterdir()):
                await runtime.upload_dir(str(artifacts_dir), artifacts_remote)
                # Also mirror delivered sources into workdir for verifiers that inspect cwd.
                await runtime.upload_dir(str(artifacts_dir), workdir)

            judge_env = dict(verifier_env or {})
            judge_env.setdefault("TRAJEVO_REWARD", f"{verifier_remote}/reward.json")
            judge_env.setdefault("TRAJEVO_ARTIFACTS", artifacts_remote)
            res = await runtime.exec(
                f"chmod +x {shlex.quote(tests_dir)}/test.sh && bash {shlex.quote(tests_dir)}/test.sh",
                cwd=workdir,
                env=judge_env,
                timeout_sec=task.verifier_timeout_sec,
            )
            with suppress(Exception):
                await runtime.download_dir(verifier_remote, str(verifier_local))
            return self.parse_verifier_outputs(
                verifier_local,
                return_code=res.return_code,
                stdout=res.stdout or "",
                stderr=res.stderr or "",
                elapsed_sec=round(time.monotonic() - started, 3),
            )
        finally:
            if owns_runtime and runtime is not None:
                with suppress(Exception):
                    await runtime.stop()

    # --- Step 5: full end-to-end episode (SFT & RL unified entry point) ----------------------

    async def run_episode(
        self,
        task_or_dir: TaskPackage | Path | str,
        *,
        session_id: str,
        work_dir: Path,
        mode: str = "agent",  # "agent" | "nop" | "oracle"
        model: ModelEndpoint | None = None,
        verifier_env: dict[str, str] | None = None,
        agent_timeout_sec: float | None = None,
    ) -> EpisodeResult:
        """Execute one complete episode:
        - `mode == "nop"`: skips starting an agent container altogether and runs the clean
          verifier container directly against an empty `artifacts/` directory (halves container
          startup time on async REST platforms while still proving empty work scores 0).
        - `mode in ("agent", "oracle")`: `start_env (agent)` -> `run_agent` ->
          `collect_artifacts` -> `stop (agent)` -> `verify (clean separate container)`.

        Stopping the agent container BEFORE starting the separate verifier container halves
        peak NPU container usage from 2 to 1 per concurrent task.
        """
        started = time.monotonic()
        task = task_or_dir if isinstance(task_or_dir, TaskPackage) else load_task_package(task_or_dir)
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)

        gateway_override = model.base_url if model is not None else None
        agent_runtime = None
        agent_workdir: str | None = None
        artifacts_dir = work_dir / "artifacts"
        agent_logs_dir = work_dir / "agent_logs"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        agent_logs_dir.mkdir(parents=True, exist_ok=True)
        agent_result = AgentRunResult(
            mode=mode,
            return_code=0 if mode == "nop" else 1,
            artifacts_dir=artifacts_dir,
            agent_logs_dir=agent_logs_dir,
        )

        try:
            if mode == "nop":
                # No agent container needed for `nop`: directly verify empty artifacts in a clean
                # verifier container so the verifier proves it never awards marks to empty work.
                verify_result = await self.verify(
                    task,
                    artifacts_dir,
                    session_id=session_id,
                    work_dir=work_dir,
                    verifier_env=verifier_env,
                )
                return EpisodeResult(
                    session_id=session_id,
                    task_name=task.name,
                    mode=mode,
                    agent=agent_result,
                    verify=verify_result,
                    work_dir=work_dir,
                    elapsed_sec=round(time.monotonic() - started, 3),
                )

            agent_runtime, agent_workdir = await self.start_env(
                task,
                session_id=session_id,
                session_dir=work_dir / "polar_agent",
                role="agent",
                gateway_url_override=gateway_override,
            )
            agent_result = await self.run_agent(
                agent_runtime,
                agent_workdir,
                task,
                mode=mode,
                model=model,
                timeout_sec=agent_timeout_sec,
            )
            artifacts_dir, agent_logs_dir, claude_sessions, collected_files, collect_error = (
                await self.collect_artifacts(agent_runtime, agent_workdir, task, work_dir)
            )
            agent_result.artifacts_dir = artifacts_dir
            agent_result.agent_logs_dir = agent_logs_dir
            agent_result.claude_sessions = claude_sessions
            agent_result.collected_files = collected_files
            agent_result.collect_error = collect_error

            if task.separate_verifier:
                # Release agent NPU container before launching the independent verifier container.
                with suppress(Exception):
                    await agent_runtime.stop()
                agent_runtime = None
                verify_result = await self.verify(
                    task,
                    artifacts_dir,
                    session_id=session_id,
                    work_dir=work_dir,
                    verifier_env=verifier_env,
                )
            else:
                verify_result = await self.verify(
                    task,
                    artifacts_dir,
                    session_id=session_id,
                    work_dir=work_dir,
                    verifier_env=verifier_env,
                    existing_runtime=agent_runtime,
                    existing_workdir=agent_workdir,
                )
            return EpisodeResult(
                session_id=session_id,
                task_name=task.name,
                mode=mode,
                agent=agent_result,
                verify=verify_result,
                work_dir=work_dir,
                elapsed_sec=round(time.monotonic() - started, 3),
                exception_type="AgentTimeoutError" if agent_result.timed_out else None,
            )
        except Exception as exc:
            return EpisodeResult(
                session_id=session_id,
                task_name=task.name,
                mode=mode,
                agent=agent_result,
                verify=VerifyResult(
                    graded=False, passed=False, score=0.0, infra_error=True,
                    reason=f"{type(exc).__name__}: {exc}",
                ),
                work_dir=work_dir,
                elapsed_sec=round(time.monotonic() - started, 3),
                exception_type=type(exc).__name__,
                exception_message=str(exc),
            )
        finally:
            if agent_runtime is not None:
                with suppress(Exception):
                    await agent_runtime.stop()
