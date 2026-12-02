#!/usr/bin/env python3
"""gpuctl: borrow an accelerator from the broker (`trajevo gpud`), use it, give it back.

The container you are in has no accelerator of its own and never will. What it has is this client
and the address of a broker that owns the machine's devices. You ask for one, send your work to it,
run commands there, read the results back, and release it. Someone else is waiting.

    gpuctl acquire [--kind K] [--ttl S]      take a device; prints the lease
    gpuctl put <local> [remote]              send a file or directory into the lease
    gpuctl get <remote> [local]              read a path back out
    gpuctl exec [--cwd D] [--timeout S] -- <argv...>     run one command; exits with its code
    gpuctl run <local> [--cwd D] -- <argv...>            put, exec, then get the directory back
    gpuctl reset                             empty the lease, keep the device
    gpuctl release                           give the device back
    gpuctl info                              the lease this shell holds

Settings come from the environment: GPUD_URL and GPUD_TOKEN (the broker and the token to acquire
with), optionally GPUD_KIND for the default kind. The lease is kept in GPUD_LEASE_FILE (by default
~/.gpuctl/lease.json), so the commands after `acquire` need no arguments. Standard library only.

Exit codes: `exec` and `run` exit with the command's own code, so a build failure reads as one.
125 is gpuctl's own failure (no broker, no device, no lease) and is never a command's verdict.
"""
from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import sys
import tarfile
from typing import NoReturn
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT_S = 7200
# `exec` and `run` exit with the command's own code, so gpuctl's own failures need a code the
# command is not expected to use: 125 is what `timeout` and `env` use for "the wrapper could not
# do its job". Whoever reads a verdict from an exit code must be able to tell a wrong answer from
# a broken machine, and the two are not the same kind of fact.
OWN_FAILURE = 125


def fail(message: str) -> NoReturn:
    print(f"gpuctl: {message}", file=sys.stderr, flush=True)
    raise SystemExit(OWN_FAILURE)


def lease_file() -> Path:
    return Path(os.environ.get("GPUD_LEASE_FILE") or (Path.home() / ".gpuctl/lease.json")).expanduser()


def call(method: str, path: str, token: str, body: object = None, raw: bytes | None = None,
         timeout: float = TIMEOUT_S) -> tuple[dict, bytes]:
    base = (os.environ.get("GPUD_URL") or "").rstrip("/")
    if not base:
        fail("GPUD_URL is not set: this environment has no broker to borrow a device from")
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    request = urllib.request.Request(f"{base}{path}", data=data, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/gzip" if raw is not None else "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = response.read()
            if response.headers.get("Content-Type", "").startswith("application/json"):
                return json.loads(payload or b"{}"), b""
            return {}, payload
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail).get("error", detail)
        except ValueError:
            pass
        fail(f"{method} {path} failed ({exc.code}): {detail}")
    except urllib.error.URLError as exc:
        fail(f"cannot reach the broker at {base}: {exc.reason}")


def held() -> dict:
    lease = holding()
    if lease is None:
        fail("no lease here: run `gpuctl acquire` first")
    return lease


def holding() -> dict | None:
    """The lease this shell holds, if it holds one."""
    path = lease_file()
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def pack(source: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        if source.is_dir():
            for item in sorted(source.rglob("*")):
                if item.is_file() or item.is_dir():
                    archive.add(item, arcname=item.relative_to(source).as_posix(), recursive=False)
        else:
            archive.add(source, arcname=source.name, recursive=False)
    return buffer.getvalue()


def unpack(data: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        archive.extractall(destination, filter="data")


def take(kind: str | None = None, ttl: float | None = None) -> dict:
    """Borrow a device. Waits while every one of them is held: the pool is the size of the machines
    there are, not of the work waiting for them."""
    token = os.environ.get("GPUD_TOKEN")
    if not token:
        fail("GPUD_TOKEN is not set: this environment may not acquire a device")
    body: dict = {"kind": kind or os.environ.get("GPUD_KIND") or None}
    if ttl:
        body["ttl_s"] = ttl
    lease, _ = call("POST", "/leases", token, {k: v for k, v in body.items() if v is not None})
    return lease


def give_back(lease: dict) -> dict:
    """Hand the device back. Its workspace is wiped, so nothing of this work is left on it."""
    result, _ = call("DELETE", f"/leases/{lease['lease']}", lease["token"])
    return result


def acquire(args: argparse.Namespace) -> int:
    lease = take(args.kind, args.ttl)
    path = lease_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lease), encoding="utf-8")
    path.chmod(0o600)
    print(json.dumps({k: v for k, v in lease.items() if k != "token"}, indent=2))
    return 0


def remote_path(lease: dict, given: str | None) -> str:
    return given or lease.get("workdir") or "/work"


def send(lease: dict, source: Path, target: str) -> dict:
    if not source.exists():
        fail(f"{source} does not exist")
    result, _ = call("PUT", f"/leases/{lease['lease']}/files?path={urllib.parse.quote(target)}",
                     lease["token"], raw=pack(source))
    return {"sent": str(source), "to": target, **result}


def read_back(lease: dict, remote: str, destination: Path) -> dict:
    """A directory arrives as its contents, so reading `/work` back into the directory that was sent
    leaves both sides holding the same files."""
    _, data = call("GET", f"/leases/{lease['lease']}/files?path={urllib.parse.quote(remote)}", lease["token"])
    unpack(data, destination)
    return {"read": remote, "into": str(destination), "bytes": len(data)}


def invoke(lease: dict, argv: list[str], cwd: str, timeout: float | None) -> int:
    """The command's own output on stdout and its own exit code, with nothing of gpuctl's mixed in:
    what reads this is a build log, and whoever reads it is deciding whether the build worked."""
    if not argv:
        fail("give a command after `--`")
    result, _ = call("POST", f"/leases/{lease['lease']}/exec", lease["token"],
                     {"argv": argv, "cwd": cwd, "timeout_s": timeout})
    sys.stdout.write(result.get("output", ""))
    sys.stdout.flush()
    return int(result.get("exit_code", 1))


def put(args: argparse.Namespace) -> int:
    print(json.dumps(send(held(), Path(args.local).resolve(), remote_path(held(), args.remote))))
    return 0


def get(args: argparse.Namespace) -> int:
    print(json.dumps(read_back(held(), args.remote, Path(args.local or ".").resolve())))
    return 0


def execute(args: argparse.Namespace) -> int:
    return invoke(held(), args.argv, args.cwd or "", args.timeout)


def run_there(args: argparse.Namespace) -> int:
    """The working loop in one command: send the directory, run in it, read it back. Editing happens
    here, building and running happen on the device, and both sides end up with the same files.

    Without a lease of your own this borrows one for the command and hands it straight back, so a
    device is held while something runs on it and not while you think about what to run next. A
    device is the scarce thing; holding one across a whole session would keep it idle for most of
    it. Hold one deliberately (`gpuctl acquire`) when a sequence of commands must share state, and
    this uses that one instead.

    What moved is said on stderr, so stdout stays the command's own output."""
    lease = holding()
    borrowed = lease is None
    if lease is None:
        lease = take()
    source = Path(args.local).resolve()
    target = remote_path(lease, args.remote)
    try:
        print(json.dumps(send(lease, source, target)), file=sys.stderr, flush=True)
        code = invoke(lease, args.argv, args.cwd or target, args.timeout)
        print(json.dumps(read_back(lease, target, source)), file=sys.stderr, flush=True)
    finally:
        if borrowed:
            # Someone else is waiting. The workspace goes with it, so nothing of this is left there.
            print(json.dumps(give_back(lease)), file=sys.stderr, flush=True)
    return code


def reset(_args: argparse.Namespace) -> int:
    lease = held()
    result, _ = call("POST", f"/leases/{lease['lease']}/reset", lease["token"])
    print(json.dumps(result))
    return 0


def release(_args: argparse.Namespace) -> int:
    lease = held()
    result = give_back(lease)
    lease_file().unlink(missing_ok=True)
    print(json.dumps(result))
    return 0


def info(_args: argparse.Namespace) -> int:
    print(json.dumps({k: v for k, v in held().items() if k != "token"}, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gpuctl", description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)

    take = commands.add_parser("acquire", help="take a device")
    take.add_argument("--kind")
    take.add_argument("--ttl", type=float, help="seconds before an unused lease is reclaimed")
    take.set_defaults(run=acquire)

    send = commands.add_parser("put", help="send a file or directory into the lease")
    send.add_argument("local")
    send.add_argument("remote", nargs="?")
    send.set_defaults(run=put)

    read = commands.add_parser("get", help="read a path back out of the lease")
    read.add_argument("remote")
    read.add_argument("local", nargs="?")
    read.set_defaults(run=get)

    call_ = commands.add_parser("exec", help="run one command in the lease")
    call_.add_argument("--cwd")
    call_.add_argument("--timeout", type=float)
    call_.set_defaults(run=execute)

    cycle = commands.add_parser("run", help="put a directory, run in it, read it back")
    cycle.add_argument("local")
    cycle.add_argument("--remote")
    cycle.add_argument("--cwd")
    cycle.add_argument("--timeout", type=float)
    cycle.set_defaults(run=run_there)

    commands.add_parser("reset", help="empty the lease, keep the device").set_defaults(run=reset)
    commands.add_parser("release", help="give the device back").set_defaults(run=release)
    commands.add_parser("info", help="the lease this shell holds").set_defaults(run=info)

    # Everything after the first `--` is the command to run on the device, never gpuctl's own
    # option. Letting argparse decide would swallow the options that follow a positional argument.
    words = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if "--" in words:
        cut = words.index("--")
        words, command = words[:cut], words[cut + 1:]
    args = parser.parse_args(words)
    args.argv = command
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
