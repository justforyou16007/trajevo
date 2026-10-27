"""Subprocess primitives: template rendering, minimal environments, run-with-timeout."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from trajevo.config import DEFAULT_ENV_PASSTHROUGH, CliTemplate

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
