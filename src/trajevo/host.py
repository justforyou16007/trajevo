"""Run an isolated native Paseo analysis daemon on the host."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess

from filelock import FileLock

from trajevo.config import ConfigError
from trajevo.fsutil import read_json, write_json
from trajevo.process import host_env, process_alive, run

VERSION = "0.14.0"


def tools_dir() -> Path:
    cache = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache"))
    return cache / "trajevo/tools" / f"paseo-{VERSION}"


def tools() -> tuple[list[str], Path, Path]:
    node = shutil.which("node")
    root = tools_dir() / "node_modules/@getpaseo"
    cli, client, page = root / "cli/dist/index.js", root / "client/dist/index.js", root / "server/dist/server/web-ui"
    if not node or not all(p.is_file() for p in (cli, client, page / "index.html")):
        raise ConfigError("host Paseo is not installed; run trajevo setup (Node.js and npm are required)")
    return [node, str(cli)], client, page


async def setup_host() -> dict:
    node = shutil.which("node")
    if not node:
        raise ConfigError("Node.js is required for host analysis")
    directory = tools_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(str(directory / ".install.lock")):
        try:
            tools()
        except ConfigError:
            npm_js = Path(node).parent / "node_modules/npm/bin/npm-cli.js"
            npm = [node, str(npm_js)] if npm_js.is_file() else [shutil.which("npm") or "npm"]
            await run(npm + ["install", "--prefix", str(directory), "--no-audit", "--no-fund",
                f"@getpaseo/cli@{VERSION}", f"@getpaseo/client@{VERSION}"], timeout=None)
        _, _, page = tools()
        shutil.copyfile(Path(__file__).parent / "resources/web/paseo-connect.html", page / "trajevo-connect.html")
    return {"version": VERSION, "path": str(directory)}


def instance(home: Path) -> dict | None:
    path = home / "paseo.pid"
    if not path.is_file():
        return None
    value = read_json(path)
    if not value.get("pid") or not process_alive(value["pid"]):
        return None
    return value


async def analysis(deployment) -> dict:
    store, config = deployment.store, deployment.config
    actor = store.data["actors"].get("analysis", {})
    if actor and actor.get("location") != "host":
        raise ConfigError("this run has a container analysis session; use a new --out directory for host analysis")
    command, _, page = tools()
    if not shutil.which("claude" if config.role("analysis").harness == "claude-code" else "codex"):
        raise ConfigError(f"install the {config.role('analysis').harness} CLI on the host for analysis")
    work, home = store.root / "work/analysis", store.root / "private/homes/analysis"
    work.mkdir(parents=True, exist_ok=True)
    home.mkdir(parents=True, exist_ok=True)
    for folder in (".claude", ".codex"):
        (home / folder).mkdir(exist_ok=True)
    for folder in (".claude/skills", ".agents/skills"):
        for skill in ("feedback", "task-texts", "fetch-github", "fetch-hf", "fetch-arxiv"):
            target = work / folder / skill
            if not target.exists():
                shutil.copytree(Path(__file__).parent / "resources/skills" / skill, target)
    paseo_home = home / ".paseo"
    connection_file = store.root / "private/analysis-connection.json"
    connection = read_json(connection_file) if connection_file.exists() else {"password": secrets.token_urlsafe(24)}
    env = host_env({**deployment.model_env("analysis", "analysis-author", local=True),
        "HOME": str(home), "USERPROFILE": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CODEX_HOME": str(home / ".codex"), "PASEO_PASSWORD": connection["password"]})
    if config.role("analysis").harness == "codex":
        directory = home / ".codex"
        directory.mkdir(exist_ok=True)
        (directory / "config.toml").write_text(
            f'model = {json.dumps(config.role("analysis").model)}\nmodel_provider = "trajevo"\n'
            '[model_providers.trajevo]\nname = "TrajEvo gateway"\n'
            f'base_url = {json.dumps(env["OPENAI_BASE_URL"])}\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n', encoding="utf-8")
    current = instance(paseo_home)
    if not current:
        write_json(paseo_home / "config.json", {"daemon": {"listen": "127.0.0.1:0", "relay": {"enabled": False}},
            "pluginsEnabled": False,
            "features": {"webUi": {"enabled": True, "distDir": str(page)},
                         "dictation": {"enabled": False}, "voiceMode": {"enabled": False}}})
        shutil.copyfile(Path(__file__).parent / "resources/web/paseo-connect.html", page / "trajevo-connect.html")
        options = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        with (store.root / "private/analysis-daemon.log").open("ab") as log:
            child = subprocess.Popen(command + ["daemon", "run", "--home", str(paseo_home)],
                cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **options)
        actor.update(location="host", role="analysis", workspace=str(work), home=str(home), launcher_pid=child.pid, url=None)
        store.data["actors"]["analysis"] = actor
        store.save()
        # Paseo writes its real bound port into its native ownership record.
        for _ in range(120):
            current = instance(paseo_home)
            if current and current.get("listen"):
                break
            if child.poll() is not None:
                raise RuntimeError("host Paseo failed to start; inspect private/analysis-daemon.log")
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError("host Paseo did not become ready; inspect private/analysis-daemon.log")
    actor.update(location="host", role="analysis", workspace=str(work), home=str(home),
        url="http://" + current["listen"], pid=current["pid"])
    write_json(connection_file, {**connection, "url": actor["url"]})
    store.data["actors"]["analysis"] = actor
    store.save()
    await deployment.ready(actor["url"])
    return actor


async def stop_analysis(store) -> None:
    actor = store.data["actors"].get("analysis", {})
    if actor.get("location") != "host":
        return
    home = store.root / "private/homes/analysis/.paseo"
    if instance(home):
        command, _, _ = tools()
        await run(command + ["daemon", "stop", "--home", str(home), "--force", "--json"],
            env=host_env(), timeout=45, log=store.root / "private/analysis-stop.log")
