"""Small subprocess boundary; execution of tasks remains Harbor's responsibility."""
from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path


def hidden_process() -> dict:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def detached_process() -> dict:
    """A paid command that must outlive this process: its own process group and no console, so
    neither Ctrl+C nor this process exiting stops it."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _creation_time(kernel, handle) -> float | None:
    from ctypes import byref, POINTER
    from ctypes import wintypes
    times = [wintypes.FILETIME() for _ in range(4)]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *[POINTER(wintypes.FILETIME)] * 4]
    if not kernel.GetProcessTimes(handle, *map(byref, times)):
        return None
    return ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) / 1e7 - 11644473600


def _proc_stat(pid: int) -> list[str] | None:
    """The fields of /proc/<pid>/stat after the command name, on Linux; None elsewhere or when gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return text.rsplit(")", 1)[-1].split()


def process_created(pid: int) -> float | None:
    """When a process started (Windows: its creation time; Linux: its start in clock ticks), which
    with its pid identifies it; None where it cannot be told."""
    if os.name != "nt":
        fields = _proc_stat(pid)
        return float(fields[19]) if fields and len(fields) > 19 else None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        return _creation_time(kernel, handle)
    finally:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)


def process_alive(pid: int, created: float | None = None) -> bool:
    """Whether `pid` runs; with `created`, a later process that reused the pid does not count."""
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
            if not (kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259):
                return False
            actual = _creation_time(kernel, handle) if created is not None else None
            return actual is None or abs(actual - created) < 0.01
        finally:
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel.CloseHandle(handle)
    fields = _proc_stat(pid)
    if fields is not None:  # Linux: a zombie has ended, and a reused pid is another process
        return fields[0] != "Z" and (created is None or len(fields) <= 19 or float(fields[19]) == created)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def host_memory_gb() -> tuple[float, float] | None:
    """The host's (available, total) memory in GB, where it can be told: producer sessions run on
    the host, outside Docker."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Status(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD), ("total", ctypes.c_ulonglong),
                        ("available", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                        ("page_available", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                        ("virtual_available", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]
        status = Status(length=ctypes.sizeof(Status))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return round(status.available / 2**30, 1), round(status.total / 2**30, 1)
    try:
        fields = {line.split(":")[0]: int(line.split()[1]) for line in Path("/proc/meminfo").read_text().splitlines()}
        return round(fields["MemAvailable"] / 2**20, 1), round(fields["MemTotal"] / 2**20, 1)
    except (OSError, KeyError, ValueError, IndexError):
        return None


def host_commit_gb() -> tuple[float, float] | None:
    """The host's (available, limit) commit charge in GB on Windows: memory processes reserved, in
    RAM or the page file. A new process fails when it runs out, however much RAM is free, so it is
    what bounds the producer sessions there."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD), ("total", ctypes.c_ulonglong),
                    ("available", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                    ("page_available", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                    ("virtual_available", ctypes.c_ulonglong), ("extended", ctypes.c_ulonglong)]
    status = Status(length=ctypes.sizeof(Status))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return round(status.page_available / 2**30, 1), round(status.page_total / 2**30, 1)


def host_env(extra: dict | None = None) -> dict[str, str]:
    """Native tools get OS/Docker settings, not unrelated host model credentials."""
    names = {"PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "SYSTEMROOT", "WINDIR", "COMSPEC",
             "PATHEXT", "TEMP", "TMP", "LANG", "LC_ALL", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
             "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH", "PROGRAMFILES", "PROGRAMDATA", "SYSTEMDRIVE"}
    return {**{k: v for k, v in os.environ.items() if k.upper() in names},
            "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "TERM": "dumb", **(extra or {})}


async def terminate_tree(pid: int, created: float | None = None, wait_s: float = 15) -> bool:
    """End a detached command and everything it started (Harbor runs Docker and agent helpers).
    Returns whether it is gone; a process that outlives the attempt is reported, never assumed dead."""
    if not process_alive(pid, created):
        return True
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, **hidden_process())
    else:
        import signal
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + wait_s
    while process_alive(pid, created):
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.2)
    return True


def live_processes(directory: Path) -> list[dict]:
    """Detached commands recorded in `directory`'s pid files that are still running."""
    from trajevo.core.fsutil import read_json
    found = []
    for path in sorted(directory.glob("*.pid.json")) if directory.is_dir() else []:
        try:
            state = read_json(path)
        except (OSError, ValueError):
            continue
        if state.get("running") and process_alive(state["pid"], state.get("created")):
            found.append({**state, "pid_file": path})
    return found


async def _run_detached(argv: list[str], *, timeout: float | None, env: dict | None, log: Path,
                        pid_file: Path, check: bool) -> str:
    """Cancelling the wait (Ctrl+C) leaves the command running and its pid file saying so; the next
    run waits for it instead of buying the work again. Only an explicit deadline terminates it."""
    from trajevo.core.fsutil import write_json
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("wb") as out:  # a file, not a pipe: the command must keep writing after we exit
        process = subprocess.Popen([*map(str, argv)], env=env, stdin=subprocess.DEVNULL, stdout=out,
                                   stderr=subprocess.STDOUT, **detached_process())
    created = process_created(process.pid)
    write_json(pid_file, {"pid": process.pid, "created": created, "started_at": time.time(), "running": True})
    deadline = None if timeout is None else time.monotonic() + timeout
    while process.poll() is None:
        if deadline is not None and time.monotonic() > deadline:
            if not await terminate_tree(process.pid, created):
                raise RuntimeError(f"{argv[0]} {argv[1]} exceeded its {timeout}s deadline and could not be ended")
            write_json(pid_file, {"pid": process.pid, "running": False, "returncode": process.poll()})
            raise TimeoutError(f"{argv[0]} {argv[1]} exceeded its {timeout}s deadline")
        await asyncio.sleep(1)
    write_json(pid_file, {"pid": process.pid, "running": False, "returncode": process.returncode})
    output = log.read_text(encoding="utf-8", errors="replace")
    if process.returncode and check:
        error = RuntimeError(f"{argv[0]} {argv[1]} failed ({process.returncode}); see {log}")
        error.add_note(output)
        raise error
    return output


async def run(argv: list[str], *, timeout: float | None = 600, env: dict | None = None,
              log: Path | None = None, pid_file: Path | None = None, separate_stderr: bool = False,
              check: bool = True, detach: bool = False) -> str:
    if detach:
        assert log is not None and pid_file is not None, "a detached command needs a log and a pid file"
        return await _run_detached(argv, timeout=timeout, env=env, log=log, pid_file=pid_file, check=check)
    process = await asyncio.create_subprocess_exec(*map(str, argv), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE if separate_stderr else asyncio.subprocess.STDOUT,
        **hidden_process())
    if pid_file:
        from trajevo.core.fsutil import write_json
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
        if process.returncode:  # the next command overwrites the log; failures are kept
            with log.with_suffix(".failures.log").open("a", encoding="utf-8") as kept:
                kept.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} exit {process.returncode}: {' '.join(map(str, argv))[:300]}\n{diagnostics[-4000:]}\n")
    if process.returncode and check:
        error = RuntimeError(f"{argv[0]} {argv[1]} failed ({process.returncode}); " +
                             (f"see {log}" if log else diagnostics[-2000:]))
        error.add_note(diagnostics)
        raise error
    return output
