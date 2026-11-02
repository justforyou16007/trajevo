"""Small subprocess boundary; execution of tasks remains Harbor's responsibility."""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path


def hidden_process() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def process_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) terminates a process on Windows; use a read-only query.
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # running but access denied
        try:
            code = wintypes.DWORD()
            kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def host_env(extra: dict | None = None) -> dict[str, str]:
    """Native tools get OS/Docker settings, not unrelated host model credentials."""
    names = {"PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR", "COMSPEC",
             "PATHEXT", "TEMP", "TMP", "LANG", "LC_ALL", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
             "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "PROGRAMFILES", "PROGRAMDATA", "SYSTEMDRIVE"}
    return {**{k: v for k, v in os.environ.items() if k.upper() in names},
            "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "TERM": "dumb", **(extra or {})}


async def run(argv: list[str], *, timeout: float | None = 600, env: dict | None = None,
              log: Path | None = None, pid_file: Path | None = None, separate_stderr: bool = False,
              check: bool = True) -> str:
    process = await asyncio.create_subprocess_exec(*map(str, argv), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
        **hidden_process())
    if pid_file:
        from trajevo.fsutil import write_json
        write_json(pid_file, {"pid": process.pid, "started_at": time.time(), "running": True})
    try:
        raw, errors = await asyncio.wait_for(process.communicate(), timeout)
    except BaseException:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 10)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        if pid_file:
            write_json(pid_file, {"pid": process.pid, "running": False, "returncode": process.returncode})
        raise
    output = raw.decode("utf-8", errors="replace")
    diagnostics = output + (errors.decode("utf-8", errors="replace") if errors else "")
    if pid_file:
        write_json(pid_file, {"pid": process.pid, "running": False, "returncode": process.returncode})
    if log:
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(diagnostics, encoding="utf-8")
    if process.returncode and check:
        error = RuntimeError(f"{argv[0]} {argv[1]} failed ({process.returncode}); " +
                             (f"see {log}" if log else diagnostics[-2000:]))
        error.add_note(diagnostics)
        raise error
    return output
