"""Docker execution side for TrajEvo handoffs: every attempt runs in its own container that
cannot reach the network, only the recording gateway.

    python run_docker.py --config exec.yaml [--harness default] [--model M] [--run-id ID] HANDOFF OUT
    python run_docker.py check --config exec.yaml --dir DIR [--dockerfile F] -- COMMAND ...
    python run_docker.py solve --config exec.yaml --solution DIR HANDOFF OUT

``check`` is for judges (TrajEvo's grading.runtime_command): COMMAND runs in the task's runtime
image, offline, with DIR mounted as its working directory. ``solve`` runs a task's reference
solution (``solve.sh``) the same way an attempt would see the task, for calibration.

Per attempt:
- image: the harness image of the task's base (``ubuntu:24.04`` default, ``ubuntu:22.04``),
  built from ``images/`` on first use; a task Dockerfile is built on top of it (its ``FROM`` is
  rewritten to the harness image), cached by content. Building may use the network.
- network: an ``--internal`` docker network (no route out) holding the task container and a
  relay container; the relay also sits on the default network and forwards to the gateway,
  which runs on this machine (exec-local's gateway, simulated user and result handling).
- the task container: ``workspace/`` copied to ``<workdir_prefix>/<workdir_name>/`` and owned
  by the non-root user, skills in a fresh claude config dir, MCP files in ``/opt/trajevo/mcp``;
  every turn is ``docker exec -u <user> … claude -p …`` (``--resume`` for later turns).
- afterwards the working directory is copied back and the containers and network removed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "exec-local" / "scripts"))
from run import (  # noqa: E402
    Attempt,
    ExecConfig,
    ExecError,
    load_exec_config,
    make_run_id,
    mcp_config,
    parse_args,
)

from trajevo.agent import Invocation, ProcessResult, minimal_env, render_template, run_process  # noqa: E402
from trajevo.config import CliTemplate  # noqa: E402
from trajevo.fsutil import write_json  # noqa: E402

IMAGES = HERE.parent / "images"
RELAY_PORT = 8080
# a stdlib TCP relay: <listen 0.0.0.0:8080> -> argv[1]:argv[2]
RELAY = r"""
import socket, sys, threading
target = (sys.argv[1], int(sys.argv[2]))
server = socket.socket(); server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("0.0.0.0", 8080)); server.listen(128)
def pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data: break
            b.sendall(data)
    except OSError: pass
    try: b.shutdown(socket.SHUT_WR)
    except OSError: pass
def handle(client):
    try: upstream = socket.create_connection(target, timeout=30)
    except OSError: client.close(); return
    upstream.settimeout(None)
    t = threading.Thread(target=pipe, args=(client, upstream), daemon=True); t.start()
    pipe(upstream, client); t.join()
    client.close(); upstream.close()
while True:
    conn, _ = server.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
"""


class DockerSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    bases: dict[str, str] = Field(default_factory=lambda: {"ubuntu:24.04": "harness-24.04.Dockerfile",
                                                          "ubuntu:22.04": "harness-22.04.Dockerfile"})
    default_base: str = "ubuntu:24.04"
    workdir_prefix: str = "/workspace"
    user: str = "agent"
    home: str = "/home/agent"
    cpus: float | None = 2
    memory: str | None = "2g"
    gateway_host: str = "host.docker.internal"  # how a container reaches this machine
    copy_in: dict[str, str] = Field(default_factory=dict)  # host path -> container path (custom harnesses)
    keep_failed: bool = False  # leave containers for inspection when a run fails


class DockerExecConfig(ExecConfig):
    docker: DockerSection = DockerSection()


def _docker(*args: str, check: bool = True, input_text: str | None = None, timeout: float = 600
            ) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                          input=input_text, timeout=timeout)
    if check and proc.returncode != 0:
        raise ExecError(f"docker {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()[-800:]}")
    return proc


def _image_exists(tag: str) -> bool:
    return _docker("image", "inspect", tag, check=False).returncode == 0


def _build(tag: str, dockerfile: Path, context: Path) -> str:
    """Build from a Dockerfile on disk (``-f -`` needs a usable TEMP, which a minimal
    environment may not have)."""
    if not _image_exists(tag):
        _docker("build", "-t", tag, "-f", str(dockerfile), str(context), timeout=3600)
    return tag


_FROM = re.compile(r"^(\s*FROM\s+)(?:--platform=\S+\s+)?(\S+)(.*)$", re.I | re.M)


def harness_image(cfg: DockerSection, base: str) -> str:
    if base not in cfg.bases:
        raise ExecError(f"unsupported base image {base!r}: choose from {sorted(cfg.bases)}")
    path = IMAGES / cfg.bases[base]
    content = path.read_bytes() + (IMAGES / "trajevo-mcp").read_bytes()  # the launcher is copied in
    tag = f"trajevo-harness:{base.split(':')[-1]}-{hashlib.sha256(content).hexdigest()[:10]}"
    return _build(tag, path, IMAGES)


def task_image(cfg: DockerSection, dockerfile: str | None, empty_context: Path) -> str:
    """The harness image, or the task Dockerfile built on top of it (its base must be supported)."""
    if not dockerfile:
        return harness_image(cfg, cfg.default_base)
    stages: set[str] = set()

    def swap(match: re.Match[str]) -> str:
        image, rest = match.group(2), match.group(3)
        alias = re.search(r"\bAS\s+(\S+)", rest, re.I)
        if image in stages:
            out = match.group(0)
        else:
            out = f"{match.group(1)}{harness_image(cfg, image)}{rest}"
        if alias:
            stages.add(alias.group(1))
        return out

    text = _FROM.sub(swap, dockerfile)
    tag = f"trajevo-task:{hashlib.sha256(text.encode()).hexdigest()[:16]}"
    empty_context.mkdir(parents=True, exist_ok=True)
    (empty_context.parent / "Dockerfile.task").write_text(text, encoding="utf-8")
    return _build(tag, empty_context.parent / "Dockerfile.task", empty_context)


class DockerAttempt(Attempt):
    def __init__(self, cfg: DockerExecConfig, *args: Any) -> None:
        super().__init__(cfg, *args)
        self.dcfg = cfg.docker
        name = re.sub(r"[^a-z0-9_.-]+", "-", self.run_id.lower())[:60]
        self.network, self.relay, self.container = f"trajevo-net-{name}", f"trajevo-relay-{name}", f"trajevo-task-{name}"
        self.config_home = PurePosixPath(self.dcfg.home) / ".trajevo"
        self.mcp_home = PurePosixPath("/opt/trajevo/mcp")  # owned by the mcp user: tools only
        self.launch_home = PurePosixPath("/opt/trajevo/launch")  # root-owned launch specs
        self.created: list[tuple[str, str]] = []
        self.failed = False

    @property
    def workdir(self) -> str:
        return str(PurePosixPath(self.dcfg.workdir_prefix) / self.workdir_name)

    def agent_gateway_url(self) -> str:
        return f"http://gateway:{RELAY_PORT}"

    def _setup_sync(self, base: str) -> dict[str, str]:
        d = self.dcfg
        dockerfile = (self.handoff / "Dockerfile").read_text(encoding="utf-8") \
            if any(c["kind"] == "dockerfile" for c in self.manifest["components"]) else None
        image = task_image(d, dockerfile, self.scratch / "empty-context")
        relay_image = harness_image(d, d.default_base)
        _docker("network", "create", "--internal", self.network)
        self.created.append(("network", self.network))
        _docker("run", "-d", "--name", self.relay, "--add-host", f"{d.gateway_host}:host-gateway",
                "--network", "bridge", relay_image, "python3", "-c", RELAY, d.gateway_host, str(self.gateway.port))
        self.created.append(("container", self.relay))
        _docker("network", "connect", "--alias", "gateway", self.network, self.relay)
        limits = [*(["--cpus", str(d.cpus)] if d.cpus else []), *(["--memory", d.memory] if d.memory else [])]
        _docker("run", "-d", "--init", "--name", self.container, "--network", self.network, *limits,
                image, "sleep", "infinity")
        self.created.append(("container", self.container))
        # staged on this machine, then copied in: settings, skills, MCP files and config
        stage = self.scratch / "stage"
        (stage / "config").mkdir(parents=True)
        write_json(stage / "config" / "settings.json", self.settings(base))
        servers = self.mcp_servers()
        resolved = mcp_config(servers, str(self.mcp_home), self.workdir)["mcpServers"]
        # the harness starts each server through the launcher as the mcp user; it never sees the data
        write_json(stage / "mcp.json", {"mcpServers": {
            name: {"command": "sudo", "args": ["-n", "-u", "mcp", "/usr/local/bin/trajevo-mcp", name]}
            for name in resolved}})
        for name, spec in resolved.items():
            write_json(stage / "launch" / f"{name}.json", {"command": spec.get("command"), "args": spec.get("args", []),
                                                          "env": spec.get("env", {}), "cwd": str(self.mcp_home)})
        _docker("exec", "-u", "root", self.container, "mkdir", "-p", self.workdir, f"{self.config_home}/skills",
                str(self.mcp_home), str(self.launch_home))
        _docker("cp", f"{self.handoff / 'workspace'}/.", f"{self.container}:{self.workdir}/")
        _docker("cp", f"{stage / 'config'}/.", f"{self.container}:{self.config_home}/")
        _docker("cp", str(stage / "mcp.json"), f"{self.container}:{self.config_home}/mcp.json")
        for name in self.skill_names():
            _docker("cp", str(self.handoff / "skills" / name), f"{self.container}:{self.config_home}/skills/{name}")
        if servers:
            _docker("cp", f"{self.handoff / 'mcp'}/.", f"{self.container}:{self.mcp_home}/")
            _docker("cp", f"{stage / 'launch'}/.", f"{self.container}:{self.launch_home}/")
            _docker("exec", "-u", "root", self.container, "sh", "-c",
                    f"chown -R root:root {self.launch_home} && chmod 644 {self.launch_home}/*.json && "
                    f"chown -R mcp:mcp {self.mcp_home} && chmod 700 {self.mcp_home}")
        for src, dst in d.copy_in.items():
            _docker("exec", "-u", "root", self.container, "mkdir", "-p", str(PurePosixPath(dst).parent))
            _docker("cp", src, f"{self.container}:{dst}")
        owner = f"{d.user}:{d.user}"
        _docker("exec", "-u", "root", self.container, "chown", "-R", owner, self.workdir, str(self.config_home))
        return {"settings": f"{self.config_home}/settings.json", "mcp_config": f"{self.config_home}/mcp.json",
                "cwd": self.workdir, "config_dir": str(self.config_home), "python": "python3", "model": self.model}

    async def setup(self, base: str) -> dict[str, str]:
        return await asyncio.to_thread(self._setup_sync, base)

    async def invoke(self, argv: list[str], variables: dict[str, str], prompt: str, budget: float,
                     stdout: Path, stderr: Path) -> ProcessResult:
        inner = render_template(CliTemplate(argv=argv), variables, prompt)
        env = [f"HOME={self.dcfg.home}", f"{self.harness.config_dir_env}={self.config_home}", "TMPDIR=/tmp"]
        env += [f"{k}={v}" for k, v in minimal_env(self.harness.env_passthrough).items()
                if k in self.harness.env_passthrough]
        prefix = ["docker", "exec", "-i", "-u", self.dcfg.user, "-w", self.workdir]
        for item in env:
            prefix += ["-e", item]
        invocation = Invocation(argv=(*prefix, self.container, *inner.argv), env={}, stdin_text=inner.stdin_text)
        result = await run_process(invocation, self.scratch, budget, stdout, stderr, minimal_env())
        if result.timed_out or result.returncode != 0:
            self.failed = True
        return result

    async def collect(self) -> None:
        if not any(kind == "container" and name == self.container for kind, name in self.created):
            return
        target = self.out / "workspace"
        target.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(_docker, "cp", f"{self.container}:{self.workdir}/.", str(target))
        if self.mcp_servers():  # the MCP servers' final state, for the judge
            (self.out / "mcp_state").mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(_docker, "cp", f"{self.container}:{self.mcp_home}/.", str(self.out / "mcp_state"))

    async def teardown(self) -> None:
        if not (self.failed and self.dcfg.keep_failed):
            for kind, name in reversed(self.created):
                if kind == "container":
                    await asyncio.to_thread(_docker, "rm", "-f", name, check=False)
                else:
                    await asyncio.to_thread(_docker, "network", "rm", name, check=False)
        await super().teardown()


def check(argv: list[str]) -> int:
    """Run a command in the task's runtime image (harness + task Dockerfile), offline, with
    ``--dir`` mounted as ``/check`` and as the working directory; returns its exit code."""
    import argparse

    parser = argparse.ArgumentParser(prog="run_docker.py check", description=check.__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--dockerfile", default="")
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the command after --")
    cfg = load_exec_config(args.config, DockerExecConfig)
    assert isinstance(cfg, DockerExecConfig)
    dockerfile = Path(args.dockerfile).read_text(encoding="utf-8") if args.dockerfile else None
    # the build context sits next to DIR: a minimal environment has no usable TEMP for docker
    scratch = args.dir.resolve().parent / f".trajevo-check-{os.getpid()}"
    try:
        image = task_image(cfg.docker, dockerfile, scratch / "context")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    limits = [*(["--cpus", str(cfg.docker.cpus)] if cfg.docker.cpus else []),
              *(["--memory", cfg.docker.memory] if cfg.docker.memory else [])]
    mount = f"type=bind,source={args.dir.resolve()},target=/check"
    try:
        return subprocess.run(["docker", "run", "--rm", "--network", "none", *limits, "--mount", mount,
                               "-w", "/check", image, *command], timeout=args.timeout).returncode
    except subprocess.TimeoutExpired:
        print(f"timed out after {args.timeout:.0f}s", file=sys.stderr)
        return 124


def solve(argv: list[str]) -> int:
    """Run a task's reference solution in its runtime, offline: the handoff's workspace at the
    working directory (``$WORKDIR``), its MCP files at ``$MCP_DIR``, the solution at
    ``$SOLUTION_DIR``; afterwards ``OUT/workspace`` and ``OUT/mcp_state`` hold the final state
    (like an attempt), ``OUT/solve.log`` the script's output. Exit code: the script's."""
    import argparse

    parser = argparse.ArgumentParser(prog="run_docker.py solve", description=solve.__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--solution", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=1800)
    parser.add_argument("handoff", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args(argv)
    cfg = load_exec_config(args.config, DockerExecConfig)
    assert isinstance(cfg, DockerExecConfig)
    d = cfg.docker
    manifest = json.loads((args.handoff / "handoff.json").read_text(encoding="utf-8"))
    workdir = str(PurePosixPath(d.workdir_prefix) / manifest["workdir_name"])
    dockerfile = (args.handoff / "Dockerfile").read_text(encoding="utf-8") \
        if (args.handoff / "Dockerfile").is_file() else None
    args.out.mkdir(parents=True, exist_ok=True)
    scratch = args.out.resolve().parent / f".trajevo-solve-{os.getpid()}"
    try:
        image = task_image(d, dockerfile, scratch / "context")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    name = f"trajevo-solve-{os.getpid()}-{hashlib.sha256(str(args.out).encode()).hexdigest()[:8]}"
    limits = [*(["--cpus", str(d.cpus)] if d.cpus else []), *(["--memory", d.memory] if d.memory else [])]
    mcp_home = "/opt/trajevo/mcp"
    log_path = args.out / "solve.log"
    _docker("run", "-d", "--init", "--name", name, "--network", "none", *limits, image, "sleep", "infinity")
    try:
        _docker("exec", "-u", "root", name, "mkdir", "-p", workdir, mcp_home, "/opt/trajevo/solution")
        _docker("cp", f"{args.handoff / 'workspace'}/.", f"{name}:{workdir}/")
        if (args.handoff / "mcp").is_dir():
            _docker("cp", f"{args.handoff / 'mcp'}/.", f"{name}:{mcp_home}/")
        _docker("cp", f"{args.solution}/.", f"{name}:/opt/trajevo/solution/")
        _docker("exec", "-u", "root", name, "chown", "-R", f"{d.user}:{d.user}", workdir, mcp_home,
                "/opt/trajevo/solution")
        env = ["-e", f"WORKDIR={workdir}", "-e", f"MCP_DIR={mcp_home}", "-e", "SOLUTION_DIR=/opt/trajevo/solution",
               "-e", f"HOME={d.home}"]
        try:
            proc = subprocess.run(["docker", "exec", "-u", d.user, "-w", workdir, *env, name, "bash",
                                   "/opt/trajevo/solution/solve.sh"], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=args.timeout)
            code, output = proc.returncode, (proc.stdout or "") + (proc.stderr or "")
        except subprocess.TimeoutExpired:
            code, output = 124, f"timed out after {args.timeout:.0f}s"
        log_path.write_text(output[-200_000:], encoding="utf-8")
        (args.out / "workspace").mkdir(parents=True, exist_ok=True)
        _docker("cp", f"{name}:{workdir}/.", str(args.out / "workspace"))
        if (args.handoff / "mcp").is_dir():
            (args.out / "mcp_state").mkdir(parents=True, exist_ok=True)
            _docker("cp", f"{name}:{mcp_home}/.", str(args.out / "mcp_state"))
    finally:
        _docker("rm", "-f", name, check=False)
    print(json.dumps({"returncode": code, "log": str(log_path)}))
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["check"]:
        return check(argv[1:])
    if argv[:1] == ["solve"]:
        return solve(argv[1:])
    args = parse_args(argv, "TrajEvo Docker execution side")
    cfg = load_exec_config(args.config, DockerExecConfig)
    assert isinstance(cfg, DockerExecConfig)
    attempt = DockerAttempt(cfg, args.harness, args.model, args.handoff, args.out, make_run_id(args.run_id))
    result = asyncio.run(attempt.run())
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
