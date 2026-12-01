#!/usr/bin/env python3
"""Run one trial or one verification inside a run's evaluation container. The host sends a gzipped
tar on stdin and reads one back on stdout; nothing else of the run is mounted here.

    launch.py trial <id>    stdin: spec.json (with the model keys), env/, seed/   -> out/
    launch.py verify <id>   stdin: out/, tests/, provided/                         -> verdict/, verifier.log
    launch.py kill <id>     end a call that outlived its limit, with every process it started

Each call works in its own directory, owned by a user reserved for it alone, so trials running side
by side cannot read each other's data. When a call ends, every process of its user ends with it.
The keys never touch the disk: they go from this process to the runner on its standard input."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import tarfile
import time

HERE = Path(__file__).resolve().parent
ROOT = Path("/trials")
CALLS, UIDS = ROOT / ".calls", ROOT / ".uids"  # root's own: who runs which call, and the users taken


def unpack(data: bytes, destination: Path) -> dict[str, bytes]:
    """Extract every member under `destination`; spec.json is kept in memory, never written."""
    kept = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.name == "spec.json":
                kept["spec.json"] = archive.extractfile(member).read()
                continue
            if not (member.isfile() or member.isdir()) or member.name.startswith("/") or ".." in Path(member.name).parts:
                continue
            archive.extract(member, destination, filter="data")
    return kept


def pack(directory: Path, names: list[str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in names:
            if (directory / name).exists():
                archive.add(directory / name, arcname=name)
    return buffer.getvalue()


def own(path: Path, uid: int) -> None:
    for current, dirs, files in os.walk(path):
        os.chown(current, uid, uid)
        for name in files:
            os.chown(os.path.join(current, name), uid, uid)


def as_user(uid: int):
    def switch():
        os.setgid(uid)
        os.setgroups([])
        os.setuid(uid)
    return switch


def run_as(uid: int, argv: list[str], cwd: Path, env: dict, stdin: bytes | None, label: str,
           timeout: float | None = None) -> tuple[int, bytes]:
    """Run `argv` as `uid` and end everything of that user once it exits. Its output goes to a file
    of root's, so a process it leaves behind holding the output open cannot keep this waiting."""
    log = CALLS / f"{label}.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(argv, cwd=cwd, env={**env, "HOME": str(cwd)}, stdout=stream, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, preexec_fn=as_user(uid))
    try:
        if stdin is not None:
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except BrokenPipeError:
                pass
        code = process.wait(timeout)
    except subprocess.TimeoutExpired:
        code = -9
    finally:
        kill_user(uid)
        process.wait()
    output = log.read_bytes()
    log.unlink(missing_ok=True)
    return code, output


def reserve() -> int:
    """A user no other call has: taken by creating its marker, which only one call can."""
    while True:
        uid = random.randint(20000, 60000)
        try:
            (UIDS / str(uid)).mkdir()
            return uid
        except FileExistsError:
            continue


def kill_user(uid: int) -> None:
    """End every process running as `uid`, including any a tool server left behind."""
    for _ in range(5):
        found = False
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open(f"/proc/{entry}/status", encoding="ascii", errors="replace") as status:
                    ids = next((line.split()[1:] for line in status if line.startswith("Uid:")), [])
                if str(uid) in ids:
                    os.kill(int(entry), signal.SIGKILL)
                    found = True
            except (OSError, ValueError):
                continue
        if not found:
            return
        time.sleep(0.1)


def release(call: dict) -> None:
    kill_user(call["uid"])
    shutil.rmtree(call["work"], ignore_errors=True)
    (CALLS / f"{call['label']}.json").unlink(missing_ok=True)
    (CALLS / f"{call['label']}.log").unlink(missing_ok=True)
    shutil.rmtree(UIDS / str(call["uid"]), ignore_errors=True)


def kill(label: str) -> int:
    path = CALLS / f"{label}.json"
    if not path.is_file():
        return 0
    call = json.loads(path.read_text())
    try:
        os.kill(call["pid"], signal.SIGKILL)
    except ProcessLookupError:
        pass
    release(call)
    return 0


def main() -> int:
    mode, label = sys.argv[1], sys.argv[2]
    if "/" in label or label.startswith("."):
        raise SystemExit(f"bad label {label}")
    for directory, permissions in ((ROOT, 0o711), (CALLS, 0o700), (UIDS, 0o700)):
        directory.mkdir(mode=permissions, exist_ok=True)
    if mode == "kill":
        return kill(label)
    data = sys.stdin.buffer.read()
    uid = reserve()
    work = ROOT / f"{label}-{uid}"
    call = {"label": label, "uid": uid, "pid": os.getpid(), "work": str(work)}
    (CALLS / f"{label}.json").write_text(json.dumps(call))
    try:
        work.mkdir(mode=0o700)
        kept = unpack(data, work)
        base = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "PYTHONUTF8": "1", "LANG": "C.UTF-8"}
        if mode == "trial":
            spec = json.loads(kept["spec.json"])
            spec.update(environment_dir=str(work / "env"), task_dir=str(work / "task"),
                        out=str(work / "out"), initial_out=str(work / "out" / ".initial"))
            (work / "task").mkdir(exist_ok=True)
            if (work / "seed").exists():
                shutil.move(str(work / "seed"), str(work / "task/seed"))
            (work / "out").mkdir(exist_ok=True)
            own(work, uid)
            # Once the runner is done nothing it started goes on changing its output.
            code, output = run_as(uid, [sys.executable, str(HERE / "runner.py"), "-", label], work, base,
                                  json.dumps(spec).encode("utf-8"), label)
            sys.stderr.buffer.write(output)
            sys.stdout.buffer.write(pack(work, ["out"]))
        elif mode == "verify":
            (work / "verdict").mkdir(exist_ok=True)
            own(work, uid)
            initial_dir = work / "out" / ".initial"
            env = {**base, "PYTHONPATH": os.pathsep.join([str(HERE), str(work / "provided"), str(work / "tests")]),
                   "TRAJEVO_OUT": str(work / "out"), "TRAJEVO_VERDICT": str(work / "verdict"),
                   **({"TRAJEVO_INITIAL": str(initial_dir)} if initial_dir.is_dir() else {}),
                   **{name: os.environ[name] for name in ("JUDGE_BASE_URL", "JUDGE_API_KEY", "JUDGE_MODEL") if name in os.environ}}
            returncode, output = run_as(uid, [sys.executable, str(work / "tests/verify.py")], work, env, None, label, timeout=1800)
            (work / "verifier.log").write_bytes(output)
            (work / "exit_code").write_text(str(returncode))
            code = 0
            sys.stdout.buffer.write(pack(work, ["verdict", "verifier.log", "exit_code"]))
        else:
            raise SystemExit(f"unknown mode {mode}")
        sys.stdout.flush()
        return code
    finally:
        release(call)


if __name__ == "__main__":
    raise SystemExit(main())
