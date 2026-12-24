"""The run's services: its model gateway, which records every model call, and the images TrajEvo
builds. Producer sessions run as CLI processes on the host (`agents/local.py`); harness trials in the
run's evaluation container (`harness/container.py`); Harbor owns its own trial containers."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import hmac
import hashlib
import re
import subprocess
import sys
import time

from aiohttp import ClientError, ClientSession
from filelock import FileLock

from trajevo.core.config import ROLES, SOLVER_CLAUDE_ENV_DEFAULTS, Config, ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.process import detached_process, live_processes, process_alive, process_created, run, terminate_tree
from trajevo.core.state import Store

PACKAGE = Path(__file__).resolve().parents[1]
ASSETS = PACKAGE / "resources"
GATEWAY_IMAGE = "trajevo-gateway:1.0.0"
RUNTIME_IMAGE = "trajevo-runtime:24.04"
# Where each role's model calls are kept: how producers (and the desk) worked is a log; what
# solvers, simulated users and judges did is evidence that trajectories are made of.
LOG_GROUPS = {"producer": "sessions", "desk": "sessions"}
MOUNTS = ("/config", "/records/sessions", "/records/trials")
# Build assignments read the reference and collect material; derive assignments work offline.
BUILD_SKILLS = ("produce", "harness-task", "harbor-task", "ascendc-testcase-design", "collect", "task-texts")
DERIVE_SKILLS = ("derive", "harness-task", "harbor-task", "ascendc-testcase-design")
ADOPT_SKILLS = ("adopt", "harness-task", "harbor-task", "ascendc-testcase-design")
SALVAGE_SKILLS = ("harness-task", "harbor-task", "ascendc-testcase-design")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def inspect(name: str) -> dict | None:
    try:
        return json.loads(await run(["docker", "inspect", name], timeout=20))[0]
    except RuntimeError:
        return None


def build_proxy() -> list[str]:
    """The proxy the host is told to use (HTTP(S)_PROXY), passed to image builds: package registries
    can be slow or unreachable without it. A proxy on the host's loopback is reached from a build
    through host.docker.internal. Build arguments of this name are not kept in the image."""
    args = []
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        if value := os.environ.get(name):
            value = value.replace("127.0.0.1", "host.docker.internal").replace("localhost", "host.docker.internal")
            args += ["--build-arg", f"{name}={value}"]
    return args


async def setup(config: Config) -> dict:
    from trajevo.agents.host import setup_host
    host = await setup_host(config)
    images = [("runtime", RUNTIME_IMAGE), ("gateway", GATEWAY_IMAGE)]
    for kind, tag in images:
        print(f"Building {tag}", flush=True)
        # A first build downloads about a gigabyte of packages; a slow registry may take an hour.
        await run(["docker", "build", *build_proxy(), "-f", str(ASSETS / f"images/{kind}.Dockerfile"), "-t", tag, str(PACKAGE)],
                  timeout=3 * 3600)
    return {"host_paseo": host, **{kind: {"tag": tag, "id": (await inspect(tag))["Id"]} for kind, tag in images}}


class DockerUnavailable(ConfigError):
    """Docker did not answer: the machine's to fix, never the task's."""


class Deployment:
    def __init__(self, store: Store, config: Config, persistent: bool = False, roles: tuple[str, ...] | None = None):
        """`persistent` keeps the gateway running across reboots and restarts on one fixed port (the
        desk's, which a Paseo provider names); a run's gateway is removed when the run ends. `roles`
        limits the gateway to those roles, so other roles' settings never restart it."""
        self.store, self.config, self.persistent, self.roles = store, config, persistent, roles
        self.private = store.layout.private
        self.private.mkdir(exist_ok=True)
        self.network = f"trajevo-{store.data['id']}"
        access = store.layout.access
        with FileLock(str(access) + ".lock", timeout=30):  # several processes of a run may start at once
            tokens = read_json(access) if access.exists() else {}
            missing = [role for role in [*ROLES, *config.roles] if role not in tokens]
            if missing:  # a role added since the run started gets its token now
                tokens.update({role: secrets.token_urlsafe(32) for role in missing})
                write_json(access, tokens)
        self.tokens = tokens

    async def owned(self, name: str) -> dict | None:
        item = await inspect(name)
        if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") != self.store.data["id"]:
            raise RuntimeError(f"container name collision: {name}")
        return item

    def _record_gateway_service(self, service: dict) -> None:
        """Merge `service` into `run.json` and refresh `self.store.data` under `manifest_lock()`.

        Must run on BOTH start and reuse paths so a sibling process whose `Store` was opened
        before the gateway started updates its own in-memory snapshot without clobbering fields
        other processes wrote meanwhile.
        """
        with self.store.manifest_lock():
            self.store.reload()
            services = self.store.data.setdefault("services", {})
            if services.get("gateway") != service:
                services["gateway"] = service
                write_json(self.store.path, self.store.data)

    def gateway_port(self, *, reload_if_missing: bool = True) -> int | None:
        """Return the gateway's listening port, reloading `run.json` when this process holds a
        stale snapshot and falling back to `harbor.gateway_port` in host-process mode."""
        port = (self.store.data.get("services") or {}).get("gateway", {}).get("port")
        if port is None and reload_if_missing:
            try:
                self.store.reload()
            except OSError:
                pass
            port = (self.store.data.get("services") or {}).get("gateway", {}).get("port")
        if port is None and self.config.harbor.gateway_process:
            port = self.config.harbor.gateway_port
        return int(port) if port is not None else None

    async def gateway(self) -> dict:
        with FileLock(str(self.store.layout.lock("gateway")), timeout=300, is_singleton=True):
            return await self._gateway_locked()

    async def _gateway_locked(self) -> dict:
        endpoints = {}
        for name, token in self.tokens.items():
            if self.roles and name not in self.roles:
                continue
            role = self.config.role(name)
            endpoint = self.config.endpoints[role.endpoint]
            endpoints[name] = {"upstream": endpoint.upstream, "model": role.model,
                "api_key": endpoint.api_key.get_secret_value() if endpoint.api_key else None,
                "auth_header": endpoint.auth_header, "access_token": token, "log_group": LOG_GROUPS.get(name, "trials")}
        if self.config.harbor.gateway_process:
            return await self._gateway_process(endpoints)
        try:
            await run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=20)
        except (RuntimeError, asyncio.TimeoutError) as exc:
            raise DockerUnavailable("Docker engine is unavailable or did not respond within 20s; check Docker before resuming") from exc
        if not await inspect(self.network):
            await run(["docker", "network", "create", "--label", f"trajevo.run={self.store.data['id']}", self.network])
        directory = self.store.layout.gateway_config
        body = {"host": "0.0.0.0", "port": 8100, "log_dir": "/records", "endpoints": endpoints}
        path = directory / "gateway.json"
        changed = not path.exists() or read_json(path) != body
        write_json(path, body)
        sessions, trials = self.store.layout.session_calls, self.store.layout.trial_calls
        sessions.mkdir(parents=True, exist_ok=True)
        trials.mkdir(parents=True, exist_ok=True)
        name = f"{self.network}-gateway"
        item = await self.owned(name)
        previous_port = self.store.data["services"].get("gateway", {}).get("port", "")
        if item and sorted(mount.get("Destination") for mount in item.get("Mounts", [])) != sorted(MOUNTS):
            # A gateway that writes where this TrajEvo no longer reads: made again, on its port.
            await run(["docker", "rm", "-f", name])
            item = None
        if item and self.persistent and not item["HostConfig"]["PortBindings"]["8100/tcp"][0]["HostPort"]:
            # Docker gives a container published on port 0 another port at every restart.
            await run(["docker", "rm", "-f", name])
            item = None
        if item and self.persistent:
            # Nothing else ever replaces a gateway that keeps running: a rebuilt image takes over here.
            image = await inspect(GATEWAY_IMAGE)
            if image and image["Id"] != item["Image"]:
                await run(["docker", "rm", "-f", name])
                item = None
        if item:
            if changed and item["State"]["Running"]:
                await run(["docker", "restart", name])
            elif not item["State"]["Running"]:
                await run(["docker", "start", name])
        else:
            if self.persistent and not previous_port:
                previous_port = free_port()
            await run(["docker", "run", "-d", "--init", *(["--restart", "unless-stopped"] if self.persistent else []),
                       "--name", name, "--network", self.network,
                       "--network-alias", "gateway", "--label", f"trajevo.run={self.store.data['id']}",
                       "-p", f"0.0.0.0:{previous_port}:8100", "--mount", f"type=bind,source={directory},target=/config,readonly",
                       "--mount", f"type=bind,source={sessions},target=/records/sessions",
                       "--mount", f"type=bind,source={trials},target=/records/trials", GATEWAY_IMAGE])
        item = await self.owned(name)
        port = int(item["NetworkSettings"]["Ports"]["8100/tcp"][0]["HostPort"])
        service = {"container": name, "port": port, "image_id": item["Image"]}
        self._record_gateway_service(service)
        await self.ready(f"http://127.0.0.1:{port}/_health")
        return service

    async def _gateway_process(self, endpoints: dict) -> dict:
        """Run the recording gateway as a host process (zero Docker dependency). Maps `sessions`
        and `trials` directly via `log_group_dirs` instead of OS directory symlinks so Windows
        hosts without SeCreateSymbolicLinkPrivilege (`WinError 1314`) work out of the box."""
        directory = self.store.layout.gateway_config
        records = self.store.layout.private / "gateway-records"
        sessions, trials = self.store.layout.session_calls, self.store.layout.trial_calls
        sessions.mkdir(parents=True, exist_ok=True)
        trials.mkdir(parents=True, exist_ok=True)
        records.mkdir(parents=True, exist_ok=True)
        port = self.config.harbor.gateway_port
        body = {
            "host": "0.0.0.0",
            "port": port,
            "log_dir": str(records),
            "log_group_dirs": {"sessions": str(sessions), "trials": str(trials)},
            "endpoints": endpoints,
        }
        path = directory / "gateway.json"
        changed = not path.exists() or read_json(path) != body
        write_json(path, body)

        name = f"{self.network}-gateway"
        service = {"container": name, "port": port, "mode": "process"}
        pid_file = self.store.layout.jobs / f"{name}.pid.json"
        state = read_json(pid_file) if pid_file.is_file() else {}
        pid, created = state.get("pid"), state.get("created")
        alive = pid is not None and process_alive(pid, created)
        if alive and not changed:
            try:
                await self.ready(f"http://127.0.0.1:{port}/_health")
                self._record_gateway_service(service)
                return service
            except RuntimeError:
                pass
        if alive and not await terminate_tree(pid, created):
            raise RuntimeError(f"gateway process {pid} would not stop")
        log_path = self.store.layout.logs / f"{name}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        argv = [sys.executable, "-m", "trajevo.data.gateway", "--config", str(path), "--port", str(port)]
        with log_path.open("wb") as out:
            process = subprocess.Popen(argv, env=os.environ.copy(), stdin=subprocess.DEVNULL,
                                       stdout=out, stderr=subprocess.STDOUT, **detached_process())
        write_json(pid_file, {"pid": process.pid, "created": process_created(process.pid),
                              "started_at": time.time(), "running": True})
        await self.ready(f"http://127.0.0.1:{port}/_health")
        self._record_gateway_service(service)
        return service

    async def ready(self, url: str) -> None:
        async with ClientSession() as client:
            for _ in range(60):
                try:
                    async with client.get(url, timeout=2) as response:
                        if response.status == 200:
                            return
                except (OSError, ClientError, asyncio.TimeoutError):
                    pass
                await asyncio.sleep(0.5)
        raise RuntimeError(f"service did not become ready: {url}")

    def model_env(self, role_name: str, run_id: str, *, inside: bool = False, local: bool = False) -> dict[str, str]:
        role = self.config.role(role_name)
        host = "127.0.0.1" if local else self.config.harbor.gateway_host
        if inside:
            root = "http://gateway:8100"
        else:
            port = self.gateway_port(reload_if_missing=True)
            if port is None:
                raise KeyError("gateway")
            root = f"http://{host}:{port}"
        kind = "sim" if role_name == "user" else "agent"
        base = f"{root}/r/{run_id}/{kind}/{role_name}"
        token = hmac.new(self.tokens[role_name].encode(), run_id.encode(), hashlib.sha256).hexdigest()
        issued = self.store.layout.private / "issued.json"
        with FileLock(str(issued) + ".lock", timeout=30):  # several processes of a run issue keys
            records = read_json(issued) if issued.exists() else {}
            if records.get(f"{role_name}/{run_id}") != token:
                records[f"{role_name}/{run_id}"] = token
                write_json(issued, records)
        solver_defaults = dict(SOLVER_CLAUDE_ENV_DEFAULTS) if role_name == "solver" and role.harness == "claude-code" else {}
        return {**solver_defaults, **role.options.get("env", {}), "ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": token,
            "ANTHROPIC_MODEL": role.model, "ANTHROPIC_DEFAULT_SONNET_MODEL": role.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": role.model, "ANTHROPIC_DEFAULT_HAIKU_MODEL": role.model,
            "OPENAI_BASE_URL": base + "/v1", "OPENAI_API_KEY": token,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}


def harbor_projects(store: Store) -> list[str]:
    """Compose project prefixes of this run's Harbor trials. Harbor names a trial's environments
    `<trial>__env` and `<trial>__verifier__...`, lowercased; a trial killed before its own cleanup
    leaves them behind, unlabelled by TrajEvo."""
    names = set()
    for base, depth in ((store.layout.evaluations, 3), (store.layout.failed_trials, 3), (store.layout.failed_trials, 4)):
        for path in base.glob("/".join(["*"] * depth)) if base.is_dir() else []:
            if path.is_dir() and "__" in path.name:
                name = re.sub(r"[^a-z0-9_-]", "-", path.name.lower())
                names.add(("" if re.match(r"[a-z0-9]", name) else "0") + name + "__")
    return sorted(names)


async def stop(store: Store, terminate_evaluations: bool = False) -> int:
    """Release what this run holds, found by label so a container created just before an
    interruption is included: producer sessions are stopped (continuing resumes them), the gateway
    and the evaluation container are removed, and so are the Harbor environments its killed trials
    left. One failure does not keep the rest running; all failures are raised at the end.

    Harbor evaluations an interrupted process left running keep the gateway they call models
    through, unless `terminate_evaluations` ends them. Returns how many still run."""
    from trajevo.agents.local import LocalSession
    label = f"label=trajevo.run={store.data['id']}"
    failures = []
    for actor_id, actor in store.data["actors"].items():
        if actor.get("location") == "local" and actor.get("process"):
            try:
                await LocalSession(store, None, actor_id).stop()
            except Exception as exc:
                failures.append(f"{actor_id}: {type(exc).__name__}: {exc}")

    async def docker(*argv: str) -> str | None:
        try:
            return await run(["docker", *argv], timeout=60)
        except Exception as exc:
            failures.append(f"{type(exc).__name__}: {exc}")
            return None

    gateway_name = f"trajevo-{store.data['id']}-gateway"
    gateway_pid_file = store.layout.jobs / f"{gateway_name}.pid.json"
    all_live = live_processes(store.layout.jobs)
    evaluations = [item for item in all_live if Path(item["pid_file"]) != gateway_pid_file]
    if terminate_evaluations:
        survivors = []
        for item in evaluations:
            if await terminate_tree(item["pid"], item.get("created")):
                write_json(item["pid_file"], {"pid": item["pid"], "running": False, "terminated": True})
            else:  # still tracked, and its gateway stays, so nothing buys its work again behind it
                failures.append(f"could not end Harbor process {item['pid']}")
                survivors.append(item)
        evaluations = survivors
    # Stop host-process gateway when no evaluations remain running (no Docker needed).
    if not evaluations and gateway_pid_file.is_file():
        gw_state = read_json(gateway_pid_file)
        gw_pid, gw_created = gw_state.get("pid"), gw_state.get("created")
        if gw_pid is not None and process_alive(gw_pid, gw_created):
            if await terminate_tree(gw_pid, gw_created):
                write_json(gateway_pid_file, {**gw_state, "running": False, "terminated": True})
            else:
                failures.append(f"could not end host gateway process {gw_pid}")
    # If this host runs in host-process gateway mode without Docker, do not fail `stop()` on missing Docker.
    if (store.data.get("services", {}).get("gateway") or {}).get("mode") == "process":
        if failures:
            raise RuntimeError("; ".join(failures))
        return len(evaluations)
    # Evaluations still running keep what they work through: the gateway and the evaluation container.
    kept = {gateway_name, f"trajevo-{store.data['id']}-eval"} if evaluations else set()
    for name in (await docker("ps", "-a", "--filter", label, "--format", "{{.Names}}") or "").split():
        if name not in kept:
            await docker("rm", "-f", name)
    if not evaluations:
        projects = tuple(harbor_projects(store))
        compose = "label=com.docker.compose.project"
        listing = await docker("ps", "-a", "--filter", compose, "--format", '{{.Label "com.docker.compose.project"}} {{.Names}}') or ""
        for project, name in (line.split(" ", 1) for line in listing.splitlines() if " " in line):
            if projects and project.startswith(projects):
                await docker("rm", "-f", name)
        listing = await docker("network", "ls", "--filter", compose, "--format", '{{.Label "com.docker.compose.project"}} {{.Name}}') or ""
        for project, name in (line.split(" ", 1) for line in listing.splitlines() if " " in line):
            if projects and project.startswith(projects):
                await docker("network", "rm", name)
        # Compose names the images it builds `<project>-<service>`; `docker images` cannot print labels.
        for image in (await docker("images", "--filter", compose, "--format", "{{.Repository}}:{{.Tag}}") or "").split():
            if projects and image.startswith(projects):
                await docker("rmi", image)
        for name in (await docker("network", "ls", "--filter", label, "--format", "{{.Name}}") or "").split():
            await docker("network", "rm", name)
    if failures:
        raise RuntimeError("; ".join(failures))
    return len(evaluations)
