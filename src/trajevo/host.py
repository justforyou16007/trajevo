"""Run an isolated native Paseo analysis daemon on the host."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import stat
import subprocess

from filelock import FileLock

from trajevo.config import ConfigError
from trajevo.fsutil import read_json, write_json
from trajevo.process import hidden_process, host_env, process_alive, run

VERSION = "0.14.0"


def tools_dir() -> Path:
    cache = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".cache"))
    return cache / "trajevo/tools" / f"paseo-{VERSION}"


def _package_root(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        package = parent / "package.json"
        if package.is_file() and read_json(package).get("name") == "@getpaseo/cli":
            return parent
    return None


def _package_tools(node: str, root: Path) -> tuple[list[str], Path, Path]:
    # Resolve dependencies from the CLI package, so npm's nested dependencies,
    # hoisted packages and pnpm links all use the matching installed SDK/server.
    script = r'''
const fs = require('node:fs'), path = require('node:path');
const root = process.argv[1], pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
const req = require('node:module').createRequire(path.join(root, 'package.json'));
let server = path.dirname(req.resolve('@getpaseo/server'));
while (!fs.existsSync(path.join(server, 'package.json')) || JSON.parse(fs.readFileSync(path.join(server, 'package.json'), 'utf8')).name !== '@getpaseo/server') {
  const parent = path.dirname(server);
  if (parent === server) throw new Error('cannot locate Paseo server package');
  server = parent;
}
console.log(JSON.stringify({cli:path.resolve(root, typeof pkg.bin === 'string' ? pkg.bin : pkg.bin.paseo),
  client:req.resolve('@getpaseo/client'), page:path.join(server, 'dist/server/web-ui')}));
'''
    value = subprocess.run([node, "-e", script, str(root)], capture_output=True, text=True,
                           encoding="utf-8", timeout=10, env=host_env(), **hidden_process())
    if value.returncode:
        raise ConfigError(f"Paseo found at {root}, but its SDK/server dependencies could not be resolved")
    data = json.loads(value.stdout)
    cli, client, page = Path(data["cli"]), Path(data["client"]), Path(data["page"])
    missing = [str(p) for p in (cli, client, page / "index.html") if not p.is_file()]
    if missing:
        raise ConfigError("Paseo installation is missing required files: " + ", ".join(missing))
    return [node, str(cli)], client, page


def tools() -> tuple[list[str], Path, Path]:
    node = shutil.which("node")
    if not node:
        raise ConfigError("Node.js is not on PATH; host analysis requires Node.js, even when Paseo is installed")
    executable = shutil.which("paseo")
    errors, roots = [], []
    if executable:
        path = Path(executable).resolve()
        for parent in (path.parent, *path.parent.parents):
            for candidate in (parent, parent / "node_modules/@getpaseo/cli", parent / "lib/node_modules/@getpaseo/cli"):
                if (candidate / "package.json").is_file() and read_json(candidate / "package.json").get("name") == "@getpaseo/cli":
                    roots.append(candidate)
        if not roots:
            errors.append(f"Paseo is on PATH at {executable}, but its npm package/SDK could not be located")
    roots.append(tools_dir() / "node_modules/@getpaseo/cli")
    for root in dict.fromkeys(roots):
        if (root / "package.json").is_file():
            try:
                return _package_tools(node, root)
            except (ConfigError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                errors.append(str(exc))
    if errors:
        raise ConfigError("; ".join(errors) + "; run trajevo setup to install an isolated runtime without changing the existing installation")
    raise ConfigError("Paseo was not found on PATH or in the TrajEvo cache; install Paseo or run trajevo setup")


def web_assets(source: Path) -> Path:
    """Keep login assets in our cache; global npm installations may be read-only."""
    login = Path(__file__).parent / "resources/web/paseo-connect.html"
    stamp = f"{source.resolve()}:{(source / 'index.html').stat().st_mtime_ns}:{hashlib.sha256(login.read_bytes()).hexdigest()}"
    directory = tools_dir().parent / "web-ui"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / hashlib.sha256(stamp.encode()).hexdigest()[:16]
    with FileLock(str(target) + ".lock"):
        if not (target / ".ready").is_file():
            shutil.copytree(source, target, dirs_exist_ok=True)
            target.chmod(target.stat().st_mode | stat.S_IWUSR)
            shutil.copyfile(login, target / "trajevo-connect.html")
            (target / ".ready").touch()
    return target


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
        command, _, page = tools()
        web_assets(page)
    root = _package_root(Path(command[1]))
    return {"version": read_json(root / "package.json")["version"], "path": str(root)}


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
    page = web_assets(page)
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
