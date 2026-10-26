"""Run claude / codex (or any) CLI agents as subprocesses.

Teacher roles write files into their working directory; the runner only checks that the
expected files exist and validate. Rollouts point a CLI at the logging gateway.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from trajevo.config import DEFAULT_ENV_PASSTHROUGH, CliTemplate, Config

log = logging.getLogger(__name__)

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Returns None when the outputs are fine, otherwise a human-readable problem description.
OutputCheck = Callable[[], "str | None"]


class AgentError(RuntimeError):
    pass


@dataclass(frozen=True)
class Invocation:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    stdin_text: str | None


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    timed_out: bool
    duration_s: float
    log_path: Path


def _fill(text: str, variables: Mapping[str, str]) -> str:
    """Replace ``{name}`` placeholders only, leaving other braces (e.g. TOML/JSON) intact."""

    def sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise AgentError(f"template variable {{{name}}} is not defined")
        return str(variables[name])

    return _PLACEHOLDER.sub(sub, text)


def render_template(template: CliTemplate, variables: Mapping[str, str]) -> Invocation:
    argv = tuple(_fill(arg, variables) for arg in template.argv)
    env = {key: _fill(value, variables) for key, value in template.env.items()}
    stdin_text = variables["prompt"] if template.stdin else None
    return Invocation(argv=argv, env=env, stdin_text=stdin_text)


def minimal_env(extra_names: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """The allow-listed part of the current environment (no API keys, tokens, proxies)."""
    names = {n.upper() for n in (*DEFAULT_ENV_PASSTHROUGH, *extra_names)}
    return {k: v for k, v in os.environ.items() if k.upper() in names}


def _resolve_executable(argv: tuple[str, ...]) -> list[str]:
    exe = shutil.which(argv[0]) or argv[0]
    return [exe, *argv[1:]]


def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the process and everything it started (background servers etc.)."""
    if sys.platform == "win32":
        if proc.returncode is None:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        return
    try:
        # The child leads its own session, so its pid is the group id even after it exited.
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


async def _feed_and_wait(proc: asyncio.subprocess.Process, stdin_text: str | None) -> None:
    if stdin_text is not None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the child exited without reading its prompt; its exit code tells the story
    await proc.wait()


async def run_process(
    invocation: Invocation,
    cwd: Path,
    timeout_s: float,
    log_path: Path,
    base_env: Mapping[str, str] | None = None,
) -> ProcessResult:
    """Run to completion or timeout; the whole process group is always reaped afterwards."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**(os.environ if base_env is None else base_env), **invocation.env}
    start = time.monotonic()
    with log_path.open("ab") as out:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_executable(invocation.argv),
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE if invocation.stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=sys.platform != "win32",  # lets _kill_tree reach grandchildren
        )
        timed_out = False
        try:
            await asyncio.wait_for(_feed_and_wait(proc, invocation.stdin_text), timeout=timeout_s)
        except asyncio.TimeoutError:
            timed_out = True
        finally:
            _kill_tree(proc)
            if proc.returncode is None:
                await proc.wait()
    return ProcessResult(
        returncode=proc.returncode,
        timed_out=timed_out,
        duration_s=round(time.monotonic() - start, 2),
        log_path=log_path,
    )


class AgentRunner:
    """Holds per-role / per-harness concurrency limits and renders CLI templates."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._limits: dict[str, asyncio.Semaphore] = {}

    def _limit(self, key: str, size: int) -> asyncio.Semaphore:
        if key not in self._limits:
            self._limits[key] = asyncio.Semaphore(size)
        return self._limits[key]

    def _base_vars(self) -> dict[str, str]:
        return {"python": sys.executable, **self._config.template_vars}

    @asynccontextmanager
    async def harness_slot(self, harness: str) -> AsyncGenerator[None, None]:
        """One slot of the harness's concurrency limit (covers setup.sh and the rollout)."""
        async with self._limit(f"harness:{harness}", self._config.harnesses[harness].concurrency):
            yield

    def rollout_env(self, harness: str) -> dict[str, str]:
        return minimal_env(self._config.harnesses[harness].env_passthrough)

    async def run_teacher(
        self, role: str, cwd: Path, prompt: str, check: OutputCheck, log_path: Path | None = None
    ) -> ProcessResult:
        """Run a teacher role until ``check`` passes or attempts run out.

        Valid outputs are accepted even if the CLI then hit its timeout.
        """
        role_cfg = self._config.roles[role]
        template = self._config.cli_templates[role_cfg.cli].teacher
        assert template is not None  # guaranteed by Config validation
        log_path = log_path or cwd / ".trajevo" / f"{role}.log"
        attempt_prompt = prompt
        problem: str | None = "not run"
        for attempt in range(1, role_cfg.max_attempts + 1):
            variables = {**self._base_vars(), "prompt": attempt_prompt, "cwd": str(cwd), "role": role}
            invocation = render_template(template, variables)
            async with self._limit(f"role:{role}", role_cfg.concurrency):
                result = await run_process(invocation, cwd, role_cfg.timeout_s, log_path)
            problem = check()
            if problem is None:
                return result
            if result.timed_out:
                problem = f"{problem} (the CLI also timed out after {role_cfg.timeout_s}s)"
            log.warning("%s attempt %d in %s failed: %s", role, attempt, cwd, problem)
            attempt_prompt = (
                f"{prompt}\n\nIMPORTANT: a previous attempt did not produce valid output files. "
                f"Problem: {problem}\nFix the files so they satisfy the contract above."
            )
        raise AgentError(f"{role} failed in {cwd}: {problem}")

    async def run_rollout(
        self, harness: str, cwd: Path, prompt: str, rollout_key: str, log_path: Path, home: Path | None = None
    ) -> ProcessResult:
        """Run the harness CLI once. Callers hold ``harness_slot`` for the concurrency limit.

        ``home`` replaces HOME so the agent cannot read the operator's dotfiles / credentials.
        """
        harness_cfg = self._config.harnesses[harness]
        template = self._config.cli_templates[harness_cfg.cli].rollout
        assert template is not None
        endpoint = self._config.endpoints[harness_cfg.endpoint]
        root = f"{self._config.gateway.url}/r/{harness_cfg.endpoint}/{rollout_key}"
        variables = {
            **self._base_vars(),
            "prompt": prompt,
            "cwd": str(cwd),
            "model": endpoint.model,
            "gateway_root": root,  # for Anthropic-style clients that append /v1/messages
            "base_url": f"{root}/v1",  # for OpenAI-style clients
            "rollout_id": rollout_key,
            "context_window": str(harness_cfg.context_window),
            "compact_at_tokens": str(harness_cfg.compact_at_tokens),
        }
        invocation = render_template(template, variables)
        env = self.rollout_env(harness)
        if home is not None:
            env["HOME"] = str(home)
        return await run_process(invocation, cwd, harness_cfg.timeout_s, log_path, base_env=env)
