"""Local agent sessions: isolated CLI runs (private config dir, HOME, minimal environment)
and the subprocess primitives under them (templates, timeouts, killing whole process trees)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.config import CliTemplate, Config, ConfigError, DEFAULT_ENV_PASSTHROUGH
from trajevo.fsutil import copy_in, copy_tree, find_named, remove_tree, safe_relative, walk_tree, write_json

# --- subprocesses ----------------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class TemplateError(RuntimeError):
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
    stdout_path: Path
    stderr_path: Path


def fill(text: str, variables: Mapping[str, str]) -> str:
    """Replace ``{name}`` placeholders only, leaving other braces (TOML/JSON) intact."""

    def sub(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in variables:
            raise TemplateError(f"template variable {{{name}}} is not defined")
        return str(variables[name])

    return _PLACEHOLDER.sub(sub, text)


def render_template(template: CliTemplate, variables: Mapping[str, str], prompt: str | None) -> Invocation:
    argv = tuple(fill(arg, variables) for arg in template.argv)
    env = {key: fill(value, variables) for key, value in template.env.items()}
    return Invocation(argv=argv, env=env, stdin_text=prompt if template.stdin else None)


def minimal_env(extra_names: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """The allow-listed part of the current environment (no API keys, tokens, proxies)."""
    names = {n.upper() for n in (*DEFAULT_ENV_PASSTHROUGH, *extra_names)}
    return {k: v for k, v in os.environ.items() if k.upper() in names}


def _resolve_executable(argv: tuple[str, ...]) -> list[str]:
    exe = shutil.which(argv[0]) or argv[0]
    return [exe, *argv[1:]]


CREATE_SUSPENDED = 0x00000004
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000


class _WindowsJob:
    """A Job Object holding the child and everything it starts, so the whole tree can be
    killed even after the direct child has exited (taskkill /T cannot find orphans).

    The child is created suspended and resumed only after it joined the job: launchers
    (venv python.exe, npm .cmd shims) start their real process immediately. The job is
    kill-on-close, so the tree also dies when trajevo itself is killed.
    """

    def __init__(self, pid: int) -> None:
        import ctypes
        from ctypes import wintypes

        class _Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class _Io(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class _Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", _Io),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll")
        self._k32.CreateJobObjectW.restype = ctypes.c_void_p
        self._k32.OpenProcess.restype = ctypes.c_void_p
        self._k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        self._k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self._k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        self._k32.CloseHandle.argtypes = [ctypes.c_void_p]
        ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]
        self.handle = self._k32.CreateJobObjectW(None, None)
        if self.handle:
            info = _Extended()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            self._k32.SetInformationJobObject(self.handle, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                              ctypes.byref(info), ctypes.sizeof(info))
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE | PROCESS_SUSPEND_RESUME
        process = self._k32.OpenProcess(0x0100 | 0x0001 | 0x0800, False, pid)
        try:
            self.assigned = bool(self.handle and process and self._k32.AssignProcessToJobObject(self.handle, process))
        finally:
            if process:
                ntdll.NtResumeProcess(process)  # always resume, joined or not
                self._k32.CloseHandle(process)

    def kill(self) -> None:
        if self.handle:
            self._k32.TerminateJobObject(self.handle, 1)
            self._k32.CloseHandle(self.handle)
            self.handle = None


def _kill_tree(proc: asyncio.subprocess.Process, job: _WindowsJob | None = None) -> None:
    """Kill the process and everything it started (background servers etc.)."""
    if sys.platform == "win32":
        if job is not None and job.assigned:
            job.kill()
        elif proc.returncode is None:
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
    stdout_path: Path,
    stderr_path: Path,
    base_env: Mapping[str, str],
) -> ProcessResult:
    """Run to completion or timeout; the whole process group is always reaped afterwards."""
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**base_env, **invocation.env}
    start = time.monotonic()
    with stdout_path.open("ab") as out, stderr_path.open("ab") as err:
        proc = await asyncio.create_subprocess_exec(
            *_resolve_executable(invocation.argv),
            cwd=str(cwd),
            env=env,
            stdin=asyncio.subprocess.PIPE if invocation.stdin_text is not None else asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=sys.platform != "win32",  # lets _kill_tree reach grandchildren
            **({"creationflags": CREATE_SUSPENDED} if sys.platform == "win32" else {}),
        )
        job = _WindowsJob(proc.pid) if sys.platform == "win32" else None
        timed_out = False
        try:
            await asyncio.wait_for(_feed_and_wait(proc, invocation.stdin_text), timeout=max(timeout_s, 0.001))
        except asyncio.TimeoutError:
            timed_out = True
        finally:
            _kill_tree(proc, job)
            if proc.returncode is None:
                await proc.wait()
    return ProcessResult(
        returncode=proc.returncode,
        timed_out=timed_out,
        duration_s=round(time.monotonic() - start, 2),
        stdout_path=stdout_path,
        stderr_path=stderr_path,
    )


# --- sessions -------------------------------------------------------------------------------------

log = logging.getLogger(__name__)

# claude-code reads these from its cwd upwards: none may sit above the sandbox
_PROJECT_MEMORY = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".git")
_QUIET_ENV = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
              "DISABLE_ERROR_REPORTING": "1"}

Check = Callable[[Path], list[str]]


class AgentError(RuntimeError):
    pass


def host_env(config: Config, extra_names: list[str] | tuple[str, ...] = ()) -> dict[str, str]:
    """A host worker inherits the original path base, never the agent's sandbox cwd."""
    from trajevo.config import INVOCATION_DIR_ENV
    env = minimal_env(extra_names)
    env[INVOCATION_DIR_ENV] = config.template_vars.get("invocation_dir", str(Path.cwd().resolve()))
    return env


def safe_id(text: str, limit: int = 40) -> str:
    return (re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-") or "x")[:limit]


def sandbox_problems(config: Config) -> list[str]:
    if not config.sandbox_check:
        return []
    return memory_problems(config.sandbox_root, "sandbox_root")


def memory_problems(path: Path, label: str) -> list[str]:
    """claude reads CLAUDE.md and git context from its cwd upwards: a session's cwd must not lie
    below either, or the operator's instructions end up in the agent's context."""
    path = path.resolve()
    found = [directory / name for directory in (path, *path.parents) for name in _PROJECT_MEMORY
             if (directory / name).exists()]
    return [f"{label} is below {f}; move it outside any git repo / CLAUDE.md tree" for f in found]


def _scratch(config: Config, role: str, hint: str) -> Path:
    parent = config.sandbox_root / "agents"
    parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(config.sandbox_root, 0o711)
        os.chmod(parent, 0o711)  # enterable, not listable: siblings stay hidden
    work = parent / f"{safe_id(role, 16)}-{safe_id(hint, 32)}-{secrets.token_hex(8)}"
    for sub in ("work", "home", "tmp", "config"):
        (work / sub).mkdir(parents=True)
    return work


def _settings(config: Config, role: str, model: str | None = None) -> dict[str, Any]:
    settings = json.loads(json.dumps(config.agents.settings))  # deep copy
    settings["env"] = {**_QUIET_ENV, **(settings.get("env") or {})}
    model = model or config.model_for(role)
    if model:
        settings["model"] = model
        settings["env"].setdefault("ANTHROPIC_MODEL", model)
    return settings


async def run_session(config: Config, role: str, prompt: str, cwd: Path, log_dir: Path, timeout_s: float,
                      env_extra: Mapping[str, str], model: str | None = None,
                      settings_extra: Mapping[str, Any] | None = None, hint: str = "") -> dict[str, Any]:
    """A long session working *in place* in ``cwd`` (a scenario environment's work dir), with a
    private config dir, HOME and TMP like ``run_agent``; nothing is copied in or out."""
    role_cfg = config.agents.role(role)
    work = await asyncio.to_thread(_scratch, config, role, hint)
    config_dir = work / "config"
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    try:
        settings = {**_settings(config, role, model), **dict(settings_extra or {})}
        write_json(config_dir / "settings.json", settings)
        for skill in role_cfg.skills:
            if not (skill / "SKILL.md").is_file():
                raise ConfigError(f"role {role}: {skill} is not a skill directory (no SKILL.md)")
            await asyncio.to_thread(copy_tree, skill, config_dir / "skills" / skill.name)
        env = minimal_env([*config.agents.env_passthrough, *role_cfg.env_passthrough])
        env.update({name: str(work / "home") for name in config.agents.home_env_vars})
        env.update({name: str(work / "tmp") for name in ("TEMP", "TMP", "TMPDIR")})
        env[config.agents.config_dir_env] = str(config_dir)
        env.update(env_extra)
        variables = {"python": sys.executable, **config.template_vars, "cwd": str(cwd),
                     "settings": str(config_dir / "settings.json"), "role": role, "model": settings.get("model", "")}
        invocation = render_template(config.agents.cli, variables, prompt)
        result = await run_process(invocation, cwd, timeout_s, log_dir / f"{role}-{hint}-{stamp}.stdout.json",
                                   log_dir / f"{role}-{hint}-{stamp}.stderr.log", env)
        cli = parse_cli_result(result.stdout_path)
    finally:
        await asyncio.to_thread(remove_tree, work)
    return {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s,
            "session_id": cli.get("session_id"), "cost_usd": cli.get("total_cost_usd"),
            "result": str(cli.get("result") or "")[-2000:], "stamp": stamp}


def parse_cli_result(stdout_path: Path) -> dict[str, Any]:
    """claude ``-p --output-format json`` prints one result object; take the last JSON dict."""
    if not stdout_path.exists():
        return {}
    text = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
    for chunk in [text, *reversed(text.splitlines())]:
        try:
            data = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


async def run_agent(
    config: Config,
    role: str,
    prompt: str,
    inputs: Mapping[str, Path],
    outputs: Mapping[str, Path],
    log_dir: Path,
    check: Check | None = None,
    optional_outputs: Mapping[str, Path] | None = None,
    hint: str = "",
) -> dict[str, Any]:
    """One session of ``role``. ``inputs``/``outputs`` map names in the session's cwd to paths
    on the local side. Returns a record with ``ok`` and ``problems``."""
    problems = sandbox_problems(config)
    if problems:
        raise ConfigError(problems[0])
    role_cfg = config.agents.role(role)
    optional_outputs = dict(optional_outputs or {})
    for name in [*inputs, *outputs, *optional_outputs]:
        try:
            safe_relative(name)
        except ValueError as exc:
            raise AgentError(f"{role}: {exc}") from exc
    work = await asyncio.to_thread(_scratch, config, role, hint)
    cwd, config_dir = work / "work", work / "config"
    stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    harness_files = config.agents.harness_files
    try:
        excluded: dict[str, list[str]] = {}
        for name, src in inputs.items():
            if not src.exists():
                raise AgentError(f"{role}: input {name}: {src} does not exist")
            if found := find_named(src, harness_files) if src.is_dir() else []:
                excluded[name] = found
            await asyncio.to_thread(copy_in, src, cwd / name, harness_files)
        settings_file = config_dir / "settings.json"
        write_json(settings_file, _settings(config, role))
        for skill in role_cfg.skills:
            if not (skill / "SKILL.md").is_file():
                raise ConfigError(f"role {role}: {skill} is not a skill directory (no SKILL.md)")
            await asyncio.to_thread(copy_tree, skill, config_dir / "skills" / skill.name)
        env = minimal_env([*config.agents.env_passthrough, *role_cfg.env_passthrough])
        env.update({name: str(work / "home") for name in config.agents.home_env_vars})
        env.update({name: str(work / "tmp") for name in ("TEMP", "TMP", "TMPDIR")})
        env[config.agents.config_dir_env] = str(config_dir)
        variables = {"python": sys.executable, **config.template_vars, "cwd": str(cwd),
                     "settings": str(settings_file), "role": role, "model": config.model_for(role) or ""}
        invocation = render_template(config.agents.cli, variables, prompt)
        result = await run_process(invocation, cwd, role_cfg.timeout_s, log_dir / f"{role}-{stamp}.stdout.json",
                                   log_dir / f"{role}-{stamp}.stderr.log", env)
        problems = []
        if result.timed_out:
            problems.append(f"the session timed out after {role_cfg.timeout_s}s")
        elif result.returncode != 0:
            problems.append(f"the CLI exited with code {result.returncode}")
        problems += [f"output {name} was not written" for name in outputs if not (cwd / name).exists()]
        for name in [*outputs, *optional_outputs]:
            if (cwd / name).is_dir():
                links = [rel for rel, _, kind in walk_tree(cwd / name) if kind != "file"]
                if links:
                    problems.append(f"output {name} may only hold regular files (found {links[:5]})")
        if not problems and check is not None:
            problems += await asyncio.to_thread(check, cwd)  # leakage checks are slow: off the loop
        if not problems:
            for name, dst in {**outputs, **optional_outputs}.items():
                if (cwd / name).exists():
                    await asyncio.to_thread(copy_in, cwd / name, dst)
        cli = parse_cli_result(result.stdout_path)
    finally:
        removed = await asyncio.to_thread(remove_tree, work)
        if not removed:
            log.warning("scratch dir %s could not be removed completely", work)
    record = {"ok": not problems, "problems": problems, "role": role, "hint": hint, "stamp": stamp,
              "returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s,
              "session_id": cli.get("session_id"), "cost_usd": cli.get("total_cost_usd"),
              "excluded_from_inputs": excluded}
    write_json(log_dir / f"{role}-{stamp}.json", record)
    return record
