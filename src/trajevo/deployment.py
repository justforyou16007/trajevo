"""Fixed author/gateway services. Harbor alone owns trial containers."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
import shutil
import hmac
import hashlib
from urllib.parse import quote

from aiohttp import ClientError, ClientSession

from trajevo.config import Config
from trajevo.fsutil import read_json, write_json
from trajevo.process import run
from trajevo.state import Store

PACKAGE = Path(__file__).resolve().parent
ASSETS = PACKAGE / "resources"
GATEWAY_IMAGE = "trajevo-gateway:1.0.0"
PASEO_CONNECT_PAGE = "/usr/local/lib/node_modules/@getpaseo/server/dist/server/web-ui/trajevo-connect.html"


async def inspect(name: str) -> dict | None:
    try:
        return json.loads(await run(["docker", "inspect", name]))[0]
    except RuntimeError:
        return None


async def setup(config: Config) -> dict:
    images = [("runtime", "trajevo-runtime:24.04"), ("author", config.paseo.image), ("gateway", GATEWAY_IMAGE)]
    for kind, tag in images:
        print(f"Building {tag}", flush=True)
        await run(["docker", "build", "-f", str(ASSETS / f"images/{kind}.Dockerfile"),
                   "-t", tag, str(PACKAGE)], timeout=1800)
    return {kind: {"tag": tag, "id": (await inspect(tag))["Id"]} for kind, tag in images}


async def author_connection(store: Store, actor_id: str) -> str:
    """Bootstrap native browser storage at this daemon's own loopback origin."""
    actor = store.data["actors"][actor_id]
    item = await inspect(actor["container"])
    if not item or item.get("Config", {}).get("Labels", {}).get("trajevo.run") != store.data["id"] or not item["State"]["Running"]:
        raise ValueError("作者容器未运行，请先恢复生产。")
    # Also works for already running containers created before the dashboard
    # gained automatic login. New containers mount this public page read-only.
    try:
        await run(["docker", "exec", actor["container"], "test", "-f", PASEO_CONNECT_PAGE])
    except RuntimeError:
        await run(["docker", "cp", str(ASSETS / "web/paseo-connect.html"), f"{actor['container']}:{PASEO_CONNECT_PAGE}"])
    connection = read_json(store.root / "private" / f"{actor_id}-connection.json")
    server_id = (store.root / "private/homes" / actor_id / ".paseo/server-id").read_text(encoding="utf-8").strip()
    data = {"server_id": server_id, "password": connection["password"],
            "label": f"TrajEvo {store.root.name} / {actor_id}", "session": actor.get("session")}
    return connection["url"].rstrip("/") + "/trajevo-connect.html#" + quote(json.dumps(data), safe="")


class Deployment:
    def __init__(self, store: Store, config: Config):
        self.store, self.config = store, config
        self.private = store.root / "private"
        self.private.mkdir(exist_ok=True)
        self.network = f"trajevo-{store.data['id']}"
        access = self.private / "access.json"
        if not access.exists():
            write_json(access, {role: secrets.token_urlsafe(32) for role in config.roles | dict.fromkeys(
                ("analysis", "author", "solver", "user", "judge"))})
        self.tokens = read_json(access)

    async def owned(self, name: str) -> dict | None:
        item = await inspect(name)
        if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") != self.store.data["id"]:
            raise RuntimeError(f"container name collision: {name}")
        return item

    async def gateway(self) -> dict:
        if not await inspect(self.network):
            await run(["docker", "network", "create", "--label", f"trajevo.run={self.store.data['id']}", self.network])
        directory = self.private / "gateway-config"
        endpoints = {}
        for name, token in self.tokens.items():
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
        if item:
            if changed and item["State"]["Running"]:
                await run(["docker", "restart", name])
            elif not item["State"]["Running"]:
                await run(["docker", "start", name])
        else:
            previous_port = self.store.data["services"].get("gateway", {}).get("port", "")
            await run(["docker", "run", "-d", "--init", "--name", name, "--network", self.network,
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

    def model_env(self, role_name: str, run_id: str, *, inside: bool = False) -> dict[str, str]:
        role = self.config.role(role_name)
        host = "127.0.0.1" if role.harness == "terminus-2" else self.config.harbor.gateway_host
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

    async def author(self, actor_id: str, role_name: str, sources: list[Path] = ()) -> dict:
        name = f"{self.network}-{actor_id}"
        actor = self.store.data["actors"].get(actor_id, {})
        work = self.store.root / "work" / actor_id
        home = self.private / "homes" / actor_id
        work.mkdir(parents=True, exist_ok=True)
        home.mkdir(parents=True, exist_ok=True)
        skills = ("feedback", "task-texts", "fetch-github", "fetch-hf", "fetch-arxiv") if role_name == "analysis" else (
            "author-task", "create-task", "rewardkit", "collect", "fetch-github", "fetch-hf", "fetch-arxiv", "mcp-template")
        for folder in (".claude/skills", ".agents/skills"):
            for skill in skills:
                destination = home / folder / skill
                if not destination.exists():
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
                     "--mount", f"type=bind,source={home},target=/home/paseo",
                     "--mount", f"type=bind,source={ASSETS / 'web/paseo-connect.html'},target={PASEO_CONNECT_PAGE},readonly"]
            for index, source in enumerate(sources):
                mount += ["--mount", f"type=bind,source={source},target=/inputs/{index},readonly"]
                # Broad user inputs must not accidentally expose this run's credentials.
                for hidden in (self.config._file, self.store.root):
                    if hidden and source.is_dir() and hidden.is_relative_to(source):
                        masked = self.private / ("empty-file" if hidden.is_file() else "empty-directory")
                        if hidden.is_file():
                            masked.touch()
                        else:
                            masked.mkdir(exist_ok=True)
                        target = f"/inputs/{index}/{hidden.relative_to(source).as_posix()}"
                        mount += ["--mount", f"type=bind,source={masked},target={target},readonly"]
            await run(["docker", "run", "-d", "--init", "--name", name, "--network", self.network,
                "--label", f"trajevo.run={self.store.data['id']}",
                "-p", f"{self.config.paseo.listen_host}:{self.config.paseo.port or ''}:6767",
                "--env-file", str(env_path), *mount, self.config.paseo.image])
        item = await self.owned(name)
        port = int(item["NetworkSettings"]["Ports"]["6767/tcp"][0]["HostPort"])
        # Password stays in the private connection file, never the public run manifest.
        write_json(self.private / f"{actor_id}-connection.json", {"url": f"http://127.0.0.1:{port}", "password": password})
        actor.update(container=name, url=f"http://127.0.0.1:{port}", role=role_name,
                     workspace=str(work), image_id=item["Image"])
        self.store.data["actors"][actor_id] = actor
        self.store.save()
        await self.ready(actor["url"])
        return actor


async def stop(store: Store) -> None:
    names = [x["container"] for x in store.data["actors"].values()]
    names += [x["container"] for x in store.data["services"].values()]
    for name in names:
        item = await inspect(name)
        if item and item.get("Config", {}).get("Labels", {}).get("trajevo.run") == store.data["id"]:
            if item["State"]["Running"]:
                await run(["docker", "stop", name], timeout=60)
            await run(["docker", "rm", name])
    network = f"trajevo-{store.data['id']}"
    item = await inspect(network)
    if item and item.get("Labels", {}).get("trajevo.run") == store.data["id"] and not item.get("Containers"):
        await run(["docker", "network", "rm", network])
