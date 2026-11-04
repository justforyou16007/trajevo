"""Use an installed Paseo CLI and its external host daemon."""
from __future__ import annotations

import json
from pathlib import Path
import shutil

from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.core.process import host_env, run


def command(prefix: list[str] | None = None) -> list[str]:
    result = list(prefix or ["paseo"])
    executable = shutil.which(result[0])
    if not executable:
        raise ConfigError("Paseo CLI not found; install it or set paseo.command to its executable argv")
    result[0] = executable
    if Path(executable).suffix.lower() in (".cmd", ".bat", ".ps1"):
        cli = Path(executable).parent / "node_modules/@getpaseo/cli/bin/paseo"
        node = shutil.which("node")
        if not node or not cli.is_file():
            raise ConfigError("set paseo.command to [node.exe, path/to/@getpaseo/cli/bin/paseo] for this installation")
        result = [node, str(cli), *result[1:]]
    return result


async def setup_host(config) -> dict:
    argv = command(config.paseo.command)
    version = await run([*argv, "--version"], env=host_env(), separate_stderr=True, timeout=30)
    return {"version": version.strip(), "command": argv}


async def daemon_status(config) -> dict:
    """The user's host Paseo daemon, started if it is stopped; it is never restarted."""
    argv = command(config.paseo.command)
    selector = ["--home", config.paseo.home] if config.paseo.home else []
    status = json.loads(await run([*argv, "daemon", "status", *selector, "--json"],
        env=host_env(), separate_stderr=True, timeout=30))
    if status.get("localDaemon") == "stopped":
        await run([*argv, "daemon", "start", *selector, "--json"], env=host_env(), separate_stderr=True, timeout=60)
        status = json.loads(await run([*argv, "daemon", "status", *selector, "--json"],
            env=host_env(), separate_stderr=True, timeout=30))
    if status.get("connectedDaemon") != "reachable":
        raise ConfigError("host Paseo is not reachable; inspect `paseo daemon status --json`")
    return status


async def host_session(deployment, actor_id: str, role: str, skills: tuple[str, ...], log_id: str,
                       work: Path | None = None) -> dict:
    """Prepare an agent that runs in the user's host Paseo daemon: its own workspace, home,
    skills and gateway credentials. The session itself is created by `Paseo.start`."""
    store, config = deployment.store, deployment.config
    actor = store.data["actors"].get(actor_id, {})
    status = await daemon_status(config)
    work, home = work or store.root / "work" / actor_id, store.root / "private/homes" / actor_id
    work.mkdir(parents=True, exist_ok=True)
    for folder in (".claude", ".codex"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    for folder in (".claude/skills", ".agents/skills"):
        for skill in skills:
            target = work / folder / skill
            if not target.exists():
                shutil.copytree(Path(__file__).resolve().parents[1] / "resources/skills" / skill, target)
    env = {**deployment.model_env(role, log_id, local=True),
        "HOME": str(home), "USERPROFILE": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CODEX_HOME": str(home / ".codex")}
    if config.role(role).harness == "codex":
        (home / ".codex/config.toml").write_text(
            f'model = {json.dumps(config.role(role).model)}\nmodel_provider = "trajevo"\n'
            '[model_providers.trajevo]\nname = "TrajEvo gateway"\n'
            f'base_url = {json.dumps(env["OPENAI_BASE_URL"])}\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n', encoding="utf-8")
    write_json(store.root / "private" / f"{actor_id}-env.json", env)
    actor.update(location="host", role=role, workspace=str(work), home=str(home),
                 url="http://" + status["listen"], server_id=status.get("serverId"), paseo_home=status.get("home"), external=True)
    store.data["actors"][actor_id] = actor
    store.save()
    return actor


async def analysis(deployment) -> dict:
    store, config = deployment.store, deployment.config
    actor = await host_session(deployment, "analysis", "analysis",
                               ("feedback", "task-texts", "fetch-github", "fetch-hf", "fetch-arxiv"), "analysis-author",
                               store.analysis_workspace)
    project = (store.data.get("desk") or {}).get("project")
    if project and not actor.get("paseo_workspace"):
        # Started from a desk conversation: list the analysis under the desk's Paseo project, named
        # after the run, instead of as a project of its own.
        argv = command(config.paseo.command)
        selector = ["--home", config.paseo.home] if config.paseo.home else []
        created = json.loads(await run([*argv, "workspace", "create", *selector, "--path", actor["workspace"], "--project", project,
                                        "--isolation", "local", "--title", f"{store.root.name} · 分析", "--json"],
                                       env=host_env(), separate_stderr=True, timeout=60))
        actor.update(paseo_workspace=created["workspaceId"], title=f"{store.root.name} 分析")
        store.save()
    return actor


async def stop_analysis(store) -> None:
    """Stop only this run's agent; the external daemon belongs to the user."""
    from trajevo.core.config import Config
    from trajevo.agents.paseo import Paseo
    actor = store.data["actors"].get("analysis", {})
    if actor.get("external") and (actor.get("session") or actor.get("pending_start")):
        await Paseo(store, Config.model_validate(store.data["config"]), "analysis").stop()
