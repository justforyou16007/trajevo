"""The desk: a Paseo project, `trajevo-desk`, whose every conversation is a TrajEvo desk agent.

`trajevo setup` prepares the desk directory (role, skill, MCP tools, permission rules) outside any
git repository, starts the desk's own model gateway, which keeps running, and registers the
"TrajEvo" provider and the project in the user's host Paseo. The operator then opens a workspace
of that project and talks; no TrajEvo process has to stay in the foreground. The desk acts only
through `trajevo mcp`, whose tools all run without a permission prompt, and each run reports its
events back to the conversation that started it (`interfaces/notify.py`).

The directory itself carries the model and the rules, because Paseo picks a provider per
conversation and may default to plain Claude: any Claude conversation here goes through the desk's
gateway, which pins `roles.desk.model`, whatever model name it asks for.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

from filelock import FileLock

from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.agents.host import command, daemon_status
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, write_inside, write_json
from trajevo.core.process import host_env, run
from trajevo.core.state import Store
from trajevo.interfaces.mcp import TOOLS

PROVIDER = "trajevo"
# Every built-in tool that reads, writes, runs or fetches anything; the desk uses its MCP tools and skill only.
DENIED = ("Bash", "TaskOutput", "TaskStop", "Read", "Glob", "Grep", "Write", "Edit", "NotebookEdit",
          "WebFetch", "WebSearch", "Task", "Agent")
# What the desk's Claude needs from its gateway environment; never the OpenAI pair or role options.
MODEL_ENV = ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
             "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")


def settings() -> dict:
    """The desk uses its tools and its skill without being asked, in whatever mode Paseo starts it;
    the built-in tools stay closed (deny holds in every mode), so its only actions are the tools'."""
    return {"enabledMcpjsonServers": ["trajevo"],
            "permissions": {"allow": [f"mcp__trajevo__{tool['name']}" for tool in TOOLS] + ["Skill"], "deny": list(DENIED)}}


def gateway_env(deployment: Deployment) -> dict[str, str]:
    env = deployment.model_env("desk", "desk", local=True)
    return {name: env[name] for name in MODEL_ENV}


def bind_directory(home: Path, deployment: Deployment) -> None:
    """Point every Claude conversation of the desk directory at the desk's gateway. A session's own
    credentials stay out of it: this token replaces them and only reaches that gateway."""
    env = gateway_env(deployment)
    write_inside(home, ".claude/settings.json", json.dumps(
        {**settings(), "env": {**env, "ANTHROPIC_AUTH_TOKEN": env["ANTHROPIC_API_KEY"]}}, indent=2))


def trust_directory(home: Path) -> None:
    """Claude Code ignores a project's allow rules until the directory is trusted, so free tools
    would ask too. Adds this one entry to the operator's Claude state and changes nothing else."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    data = read_json(path) if path.exists() else {}
    entry = data.setdefault("projects", {}).setdefault(home.as_posix(), {})
    if not entry.get("hasTrustDialogAccepted"):
        entry["hasTrustDialogAccepted"] = True
        write_json(path, data)


def mcp_servers(project: Path, config_path: Path) -> dict:
    return {"mcpServers": {"trajevo": {"type": "stdio", "command": sys.executable,
                                       "args": ["-m", "trajevo.cli", "mcp", "--project", str(project), "--config", str(config_path)]}}}


def git_root(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / ".git").exists():
            return parent
    return None


def desk_store(config: Config) -> Store:
    """State of the desk's gateway (tokens, records), inside the desk directory."""
    root = config.desk.path() / ".trajevo/state"
    store = Store(root) if (root / "run.json").exists() else Store.create(root, config, "TrajEvo desk", None)
    # The desk follows the current configuration; runs keep their own.
    store.data.update(config=config.public(), config_sha256=config.fingerprint(), status="desk")
    store.save()
    return store


async def ensure_gateway(config: Config) -> Deployment:
    """Start the desk's gateway, or restart it when the configuration (the desk model) changed. It
    keeps running across reboots; the Paseo provider reaches it on a port that never changes."""
    root = config.desk.path() / ".trajevo"
    root.mkdir(parents=True, exist_ok=True)
    # Every new desk conversation starts a tool server that runs this; one at a time touches Docker.
    with FileLock(str(root / "gateway.lock"), timeout=300):
        deployment = Deployment(desk_store(config), config, persistent=True, roles=("desk",))
        await deployment.gateway()
        bind_directory(config.desk.path(), deployment)
    return deployment


def check_place(home: Path, project: Path, paseo_home: Path) -> None:
    """One desk serves one project, and one desk uses the Paseo provider: setting up another
    project or another desk must not silently take over the first one's conversations."""
    inside = git_root(home)
    if inside:
        raise ConfigError(f"desk.home ({home}) is inside the git repository {inside}; choose a directory outside any repository")
    tools = home / ".mcp.json"
    args = read_json(tools).get("mcpServers", {}).get("trajevo", {}).get("args", []) if tools.exists() else []
    if "--project" in args and not same_path(args[args.index("--project") + 1], project):
        raise ConfigError(f"the desk at {home} serves the project {args[args.index('--project') + 1]}; "
                          "set another desk.home for this project")
    path = paseo_home / "config.json"
    entry = (read_json(path).get("agents", {}).get("providers", {}).get(PROVIDER) or {}) if path.exists() else {}
    other = entry.get("env", {}).get("CLAUDE_CONFIG_DIR")
    other_home = Path(other).parent.parent if other else None  # <desk>/.trajevo/claude
    if other_home and not same_path(str(other_home), home) and (other_home / ".trajevo/state/run.json").exists():
        raise ConfigError(f"the Paseo provider {PROVIDER!r} belongs to the desk at {other_home}; "
                          "use that desk.home, or delete that desk first")


def write_desk(home: Path, project: Path, config_path: Path) -> None:
    role = (ASSETS / "roles/desk.md").read_text(encoding="utf-8")
    for name in ("CLAUDE.md", "AGENTS.md"):
        write_inside(home, name, role)
    write_inside(home, ".mcp.json", json.dumps(mcp_servers(project, config_path), indent=2))
    write_inside(home, ".claude/settings.json", json.dumps(settings(), indent=2))  # the gateway is added once it runs
    skill = home / ".claude/skills/trajevo-desk"
    if skill.exists():
        shutil.rmtree(skill)
    shutil.copytree(ASSETS / "skills/trajevo-desk", skill)
    # User scope of the TrajEvo provider's own Claude configuration directory: the rules hold there
    # even if the directory's trust entry is lost.
    write_json(home / ".trajevo/claude/settings.json", settings())


def provider(deployment: Deployment, home: Path) -> dict:
    model = deployment.config.role("desk").model
    return {"extends": "claude", "label": "TrajEvo",
            "env": {**gateway_env(deployment), "CLAUDE_CONFIG_DIR": str(home / ".trajevo/claude")},
            "models": [{"id": model, "label": model, "isDefault": True}],
            "disallowedTools": list(DENIED),
            # Paseo's own agent tools would let the desk start agents outside these rules.
            "paseoTools": {"enabled": False}}


def merge_provider(paseo_home: Path, entry: dict) -> bool:
    """Set the TrajEvo provider in Paseo's config.json, keeping everything else as it is. Returns
    whether the file changed; the previous file is kept as config.json.bak."""
    path = paseo_home / "config.json"
    data = read_json(path) if path.exists() else {}
    providers = data.setdefault("agents", {}).setdefault("providers", {})
    if providers.get(PROVIDER) == entry:
        return False
    if path.exists():
        shutil.copy2(path, path.with_name("config.json.bak"))
    providers[PROVIDER] = entry
    write_json(path, data)
    return True


class PaseoCli:
    def __init__(self, config: Config):
        self.argv = command(config.paseo.command)
        self.selector = ["--home", config.paseo.home] if config.paseo.home else []

    async def __call__(self, *args: str, json_output: bool = True):
        output = await run([*self.argv, *args[:2], *self.selector, *(["--json"] if json_output else []), *args[2:]],
                           env=host_env(), separate_stderr=True, timeout=60)
        return json.loads(output) if json_output else output


def same_path(left: str, right: Path) -> bool:
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(str(right))


async def register(paseo: PaseoCli, home: Path, title: str, known: str | None = None) -> dict:
    """The desk's Paseo project and a first workspace; anything already there is reused, the
    workspace `trajevo` opens (`known`) first."""
    def find(projects):
        return next((item for item in projects if same_path(item["path"], home)), None)
    project = find(await paseo("project", "ls"))
    if project is None:
        await paseo("project", "create", str(home))
        project = find(await paseo("project", "ls"))
        if project is None:
            raise RuntimeError(f"Paseo did not register {home} as a project")
    if project["name"] != title:
        await paseo("project", "rename", project["projectId"], title, json_output=False)
    desks = [item for item in await paseo("workspace", "ls") if same_path(item["cwd"], home)]
    workspace = next((item for item in desks if item["workspaceId"] == known), desks[0] if desks else None)
    if workspace is None:
        workspace = await paseo("workspace", "create", "--path", str(home), "--project", project["projectId"],
                                "--isolation", "local", "--title", "TrajEvo")
    return {"project": project["projectId"], "workspace": workspace["workspaceId"]}


async def setup_desk(project: Path, config_path: Path, config: Config) -> dict:
    status = await daemon_status(config)
    paseo_home = Path(status.get("home") or config.paseo.home or Path.home() / ".paseo")
    paseo_home.mkdir(parents=True, exist_ok=True)
    # One setup at a time per Paseo, so two cannot both pass the ownership checks.
    with FileLock(str(paseo_home / "trajevo-setup.lock"), timeout=600):
        return await register_desk(project.resolve(), config_path, config, status, paseo_home)


async def register_desk(project: Path, config_path: Path, config: Config, status: dict, paseo_home: Path) -> dict:
    home, paseo = config.desk.path(), PaseoCli(config)
    check_place(home, project, paseo_home)
    home.mkdir(parents=True, exist_ok=True)
    write_desk(home, project, config_path.resolve())
    trust_directory(home)
    deployment = await ensure_gateway(config)
    merge_provider(paseo_home, provider(deployment, home))
    # Every time, so a reload that failed before is not skipped; the daemon keeps running.
    await paseo("reload", json_output=False)
    store = deployment.store
    ids = await register(paseo, home, config.desk.title, (store.data.get("paseo") or {}).get("workspace"))
    store.data["paseo"] = {**ids, "url": "http://" + status["listen"], "server_id": status.get("serverId")}
    store.save()
    return {"desk": str(home), "project": config.desk.title, "link": link(config)}


def link(config: Config) -> str | None:
    """The Paseo page of the desk's first workspace, once `trajevo setup` registered it."""
    path = config.desk.path() / ".trajevo/state/run.json"
    paseo = read_json(path).get("paseo") if path.exists() else None
    if not paseo:
        return None
    return f"{paseo['url'].rstrip('/')}/h/{paseo['server_id']}/workspace/{paseo['workspace']}"


def desk_project(config: Config) -> str | None:
    path = config.desk.path() / ".trajevo/state/run.json"
    return ((read_json(path).get("paseo") or {}) if path.exists() else {}).get("project")
