"""Fixed author/gateway services. Harbor alone owns trial containers."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
import shutil
import socket
import hmac
import hashlib
import re
from urllib.parse import quote

from aiohttp import ClientError, ClientSession

from trajevo.core.config import ROLES, Config, ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.core.process import live_processes, run, terminate_tree
from trajevo.core.state import Store

PACKAGE = Path(__file__).resolve().parents[1]
ASSETS = PACKAGE / "resources"
GATEWAY_IMAGE = "trajevo-gateway:1.0.0"
RUNTIME_IMAGE = "trajevo-runtime:24.04"
# Harbor 0.25 declares `harbor check` on this image; its OS is inspected even when overridden.
REVIEW_IMAGE = "python:3.13-slim"
PASEO_CONNECT_PAGE = "/usr/local/lib/node_modules/@getpaseo/server/dist/server/web-ui/trajevo-connect.html"
AGENT_OUTBOX = "/workspace/.trajevo/host"


def outbox(store: Store, actor_id: str) -> Path:
    """The host-owned directory of files the host writes for one agent (read-only to authors)."""
    path = store.root / "outbox" / actor_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def inspect(name: str) -> dict | None:
    try:
        return json.loads(await run(["docker", "inspect", name], timeout=20))[0]
    except RuntimeError:
        return None


async def setup(config: Config) -> dict:
    from trajevo.agents.host import setup_host
    host = await setup_host(config)
    images = [("runtime", RUNTIME_IMAGE), ("author", config.paseo.image), ("gateway", GATEWAY_IMAGE)]
    for kind, tag in images:
        print(f"Building {tag}", flush=True)
        await run(["docker", "build", "-f", str(ASSETS / f"images/{kind}.Dockerfile"),
                   "-t", tag, str(PACKAGE)], timeout=1800)
    if config.harbor.review:
        print(f"Pulling {REVIEW_IMAGE}", flush=True)
        await run(["docker", "pull", REVIEW_IMAGE], timeout=1800)
        images.append(("review", REVIEW_IMAGE))
    return {"host_paseo": host, **{kind: {"tag": tag, "id": (await inspect(tag))["Id"]} for kind, tag in images}}


async def author_connection(store: Store, actor_id: str) -> str | None:
    """Bootstrap native browser storage at an author daemon's own loopback origin, or None when
    this author has no running container.

    The small bootstrap page is mounted read-only by the author service."""
    actor = store.data["actors"][actor_id]
    item = await inspect(actor["container"])
    if not item or item.get("Config", {}).get("Labels", {}).get("trajevo.run") != store.data["id"] or not item["State"]["Running"]:
        return None
    connection = read_json(store.root / "private" / f"{actor_id}-connection.json")
    server_id = (store.root / "private/homes" / actor_id / ".paseo/server-id").read_text(encoding="utf-8").strip()
    data = {"server_id": server_id, "password": connection["password"],
            "label": f"TrajEvo {store.root.name} / {actor_id}", "session": actor.get("session")}
    return connection["url"].rstrip("/") + "/trajevo-connect.html#" + quote(json.dumps(data), safe="")


class Deployment:
    def __init__(self, store: Store, config: Config, persistent: bool = False, roles: tuple[str, ...] | None = None):
        """`persistent` keeps the gateway running across reboots and restarts on one fixed port (the
        desk's, which a Paseo provider names); a run's gateway is removed when the run ends. `roles`
        limits the gateway to those roles, so other roles' settings never restart it."""
        self.store, self.config, self.persistent, self.roles = store, config, persistent, roles
        self.private = store.root / "private"
        self.private.mkdir(exist_ok=True)
        self.network = f"trajevo-{store.data['id']}"
        access = self.private / "access.json"
        if not access.exists():
            write_json(access, {role: secrets.token_urlsafe(32) for role in config.roles | dict.fromkeys(
                ROLES)})
        self.tokens = read_json(access)

    async def owned(self, name: str) -> dict | None:
        item = await inspect(name)
        if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") != self.store.data["id"]:
            raise RuntimeError(f"container name collision: {name}")
        return item

    async def gateway(self) -> dict:
        try:
            await run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=20)
        except (RuntimeError, asyncio.TimeoutError) as exc:
            raise ConfigError("Docker engine is unavailable or did not respond within 20s; check Docker before resuming") from exc
        if not await inspect(self.network):
            await run(["docker", "network", "create", "--label", f"trajevo.run={self.store.data['id']}", self.network])
        directory = self.private / "gateway-config"
        endpoints = {}
        for name, token in self.tokens.items():
            if self.roles and name not in self.roles:
                continue
            role = self.config.role(name)
            endpoint = self.config.endpoints[role.endpoint]
            endpoints[name] = {"upstream": endpoint.upstream, "model": role.model,
                "api_key": endpoint.api_key.get_secret_value() if endpoint.api_key else None,
                "auth_header": endpoint.auth_header, "access_token": token}
        body = {"host": "0.0.0.0", "port": 8100, "log_dir": "/records", "endpoints": endpoints}
        path = directory / "gateway.json"
        changed = not path.exists() or read_json(path) != body
        write_json(path, body)
        records = self.private / "records"
        records.mkdir(exist_ok=True)
        name = f"{self.network}-gateway"
        item = await self.owned(name)
        previous_port = self.store.data["services"].get("gateway", {}).get("port", "")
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
                       "-p", f"127.0.0.1:{previous_port}:8100", "--mount", f"type=bind,source={directory},target=/config,readonly",
                       "--mount", f"type=bind,source={records},target=/records", GATEWAY_IMAGE])
        item = await self.owned(name)
        port = int(item["NetworkSettings"]["Ports"]["8100/tcp"][0]["HostPort"])
        service = {"container": name, "port": port, "image_id": item["Image"]}
        self.store.data["services"]["gateway"] = service
        self.store.save()
        await self.ready(f"http://127.0.0.1:{port}/_health")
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
        host = "127.0.0.1" if local or role.harness == "terminus-2" else self.config.harbor.gateway_host
        root = "http://gateway:8100" if inside else (
            f"http://{host}:{self.store.data['services']['gateway']['port']}")
        kind = "sim" if role_name == "user" else "agent"
        base = f"{root}/r/{run_id}/{kind}/{role_name}"
        token = hmac.new(self.tokens[role_name].encode(), run_id.encode(), hashlib.sha256).hexdigest()
        issued = self.private / "issued.json"
        records = read_json(issued) if issued.exists() else {}
        records[f"{role_name}/{run_id}"] = token
        write_json(issued, records)
        return {**role.options.get("env", {}), "ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": token,
            "ANTHROPIC_MODEL": role.model, "ANTHROPIC_DEFAULT_SONNET_MODEL": role.model,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": role.model, "ANTHROPIC_DEFAULT_HAIKU_MODEL": role.model,
            "OPENAI_BASE_URL": base + "/v1", "OPENAI_API_KEY": token,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}

    async def analysis(self) -> dict:
        from trajevo.agents.host import analysis
        return await analysis(self)

    async def author(self, actor_id: str, role_name: str = "author") -> dict:
        name = f"{self.network}-{actor_id}"
        actor = self.store.data["actors"].get(actor_id, {})
        work = self.store.root / "work" / actor_id
        home = self.private / "homes" / actor_id
        # The outbox mount point is created here: if Docker had to create it, the author's own
        # .trajevo directory would be root-owned and it could not submit.
        (work / AGENT_OUTBOX.removeprefix("/workspace/")).mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True)
        skills = ("author-task", "task-audit", "create-task", "rewardkit", "collect", "fetch-github", "fetch-hf", "fetch-arxiv", "mcp-template")
        for folder in (".claude/skills", ".agents/skills"):
            for skill in skills:
                # Refreshed on every start, so a continued author reads the current skills.
                destination = home / folder / skill
                shutil.rmtree(destination, ignore_errors=True)
                shutil.copytree(ASSETS / "skills" / skill, destination)
        connection = self.private / f"{actor_id}-connection.json"
        password = read_json(connection)["password"] if connection.exists() else secrets.token_urlsafe(24)
        env = {**self.model_env(role_name, f"{actor_id}-author", inside=True), "PASEO_PASSWORD": password}
        env_path = self.private / f"{actor_id}.env"
        env_path.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n", encoding="utf-8")
        if self.config.role(role_name).harness == "codex":
            directory = home / ".codex"
            directory.mkdir(exist_ok=True)
            (directory / "config.toml").write_text(
                f'model = {json.dumps(self.config.role(role_name).model)}\nmodel_provider = "trajevo"\n'
                '[model_providers.trajevo]\nname = "TrajEvo gateway"\n'
                f'base_url = {json.dumps(env["OPENAI_BASE_URL"])}\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n',
                encoding="utf-8")
        item = await self.owned(name)
        if item:
            if not item["State"]["Running"]:
                await run(["docker", "start", name])
        else:
            mount = ["--mount", f"type=bind,source={work},target=/workspace",
                     # Host-written messages, reports and transcripts live outside the author's
                     # writable tree, so nothing the author plants can redirect a host write.
                     "--mount", f"type=bind,source={outbox(self.store, actor_id)},target={AGENT_OUTBOX},readonly",
                     "--mount", f"type=bind,source={home},target=/home/paseo",
                     "--mount", f"type=bind,source={ASSETS / 'web/paseo-connect.html'},target={PASEO_CONNECT_PAGE},readonly"]
            await run(["docker", "run", "-d", "--init", "--name", name, "--network", self.network,
                "--label", f"trajevo.run={self.store.data['id']}",
                "-p", f"{self.config.paseo.listen_host}:{self.config.paseo.port or ''}:6767",
                "--env-file", str(env_path), *mount, self.config.paseo.image])
        item = await self.owned(name)
        port = int(item["NetworkSettings"]["Ports"]["6767/tcp"][0]["HostPort"])
        # Password stays in the private connection file, never the public run manifest.
        write_json(self.private / f"{actor_id}-connection.json", {"url": f"http://127.0.0.1:{port}", "password": password})
        actor.update(location="container", container=name, url=f"http://127.0.0.1:{port}", role=role_name,
                     workspace=str(work), image_id=item["Image"])
        self.store.data["actors"][actor_id] = actor
        self.store.save()
        await self.ready(actor["url"])
        return actor

    async def author_running(self, actor_id: str) -> bool:
        item = await self.owned(f"{self.network}-{actor_id}")
        return bool(item and item["State"]["Running"])

    async def stop_author(self, actor_id: str) -> None:
        """Stop one owned author container and keep it: starting it again resumes the same session."""
        item = await self.owned(f"{self.network}-{actor_id}")
        if item and item["State"]["Running"]:
            await run(["docker", "stop", f"{self.network}-{actor_id}"], timeout=60)

    async def remove_author(self, actor_id: str) -> None:
        """Remove one owned author container; its next start mounts a fresh workspace."""
        name = f"{self.network}-{actor_id}"
        item = await self.owned(name)
        if item:
            if item["State"]["Running"]:
                await run(["docker", "stop", name], timeout=60)
            await run(["docker", "rm", name])


def harbor_projects(store: Store) -> list[str]:
    """Compose project prefixes of this run's Harbor trials. Harbor names a trial's environments
    `<trial>__env` and `<trial>__verifier__...`, lowercased; a trial killed before its own cleanup
    leaves them behind, unlabelled by TrajEvo."""
    names = set()
    for base, depth in ((store.root / "evaluations", 3), (store.root / "private/failed-trials", 3),
                        (store.root / "private/failed-trials", 4)):
        for path in base.glob("/".join(["*"] * depth)) if base.is_dir() else []:
            if path.is_dir() and "__" in path.name:
                name = re.sub(r"[^a-z0-9_-]", "-", path.name.lower())
                names.add(("" if re.match(r"[a-z0-9]", name) else "0") + name + "__")
    return sorted(names)


async def stop(store: Store, terminate_evaluations: bool = False) -> int:
    """Release what this run holds, found by label so a container created just before an interruption
    is included: author containers are stopped and kept (continuing starts them again with the same
    sessions), the gateway is removed, and so are the Harbor environments (containers, networks, built
    images) its killed trials left. One failure does not keep the rest running; all failures are
    raised at the end.

    Harbor evaluations an interrupted process left running in the background keep the gateway they
    call models through, unless `terminate_evaluations` ends them. Returns how many still run."""
    from trajevo.agents.host import stop_analysis
    label = f"label=trajevo.run={store.data['id']}"
    failures = []
    try:
        await stop_analysis(store)
    except Exception as exc:
        failures.append(f"{type(exc).__name__}: {exc}")

    async def docker(*argv: str) -> str | None:
        try:
            return await run(["docker", *argv], timeout=60)
        except Exception as exc:
            failures.append(f"{type(exc).__name__}: {exc}")
            return None

    evaluations = live_processes(store.root / "private/jobs")
    if terminate_evaluations:
        survivors = []
        for item in evaluations:
            if await terminate_tree(item["pid"], item.get("created")):
                write_json(item["pid_file"], {"pid": item["pid"], "running": False, "terminated": True})
            else:  # still tracked, and its gateway stays, so nothing buys its work again behind it
                failures.append(f"could not end Harbor process {item['pid']}")
                survivors.append(item)
        evaluations = survivors
    gateway = f"trajevo-{store.data['id']}-gateway"
    authors = []
    for name in (await docker("ps", "-a", "--filter", label, "--format", "{{.Names}}") or "").split():
        if name != gateway:
            authors.append(name)
            await docker("stop", name)
        elif not evaluations and await docker("stop", name) is not None:
            await docker("rm", name)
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
        if not authors:  # the kept authors stay attached to the run's network
            for name in (await docker("network", "ls", "--filter", label, "--format", "{{.Name}}") or "").split():
                await docker("network", "rm", name)
    if failures:
        raise RuntimeError("; ".join(failures))
    return len(evaluations)
