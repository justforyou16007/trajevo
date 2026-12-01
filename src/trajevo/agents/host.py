"""The host side of sessions: the Paseo CLI the desk lives in (found, checked, never restarted) and
each producer session's workspace, home, skills and gateway tokens."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import time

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


_STATUS: dict[str, tuple[float, dict]] = {}
STATUS_FRESH_S = 60


async def daemon_status(config, attempts: int = 3) -> dict:
    """The user's host Paseo daemon, started if it is stopped; it is never restarted. A busy daemon
    that does not answer at once is asked again; an answer is reused for a minute, since each
    command takes seconds and every new session asks."""
    cached = _STATUS.get(str(config.paseo.home))
    if cached and time.monotonic() - cached[0] < STATUS_FRESH_S:
        return cached[1]
    for attempt in range(attempts):
        try:
            status = await _daemon_status(config)
            _STATUS[str(config.paseo.home)] = (time.monotonic(), status)
            return status
        except (ConfigError, RuntimeError, asyncio.TimeoutError, ValueError):
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(5)
    raise AssertionError("unreachable")


async def _daemon_status(config) -> dict:
    argv = command(config.paseo.command)
    selector = ["--home", config.paseo.home] if config.paseo.home else []
    status = json.loads(await run([*argv, "daemon", "status", *selector, "--json"],
        env=host_env(), separate_stderr=True, timeout=90))
    if status.get("localDaemon") == "stopped":
        await run([*argv, "daemon", "start", *selector, "--json"], env=host_env(), separate_stderr=True, timeout=120)
        status = json.loads(await run([*argv, "daemon", "status", *selector, "--json"],
            env=host_env(), separate_stderr=True, timeout=90))
    if status.get("connectedDaemon") != "reachable":
        raise ConfigError("host Paseo is not reachable; inspect `paseo daemon status --json`")
    return status


async def host_session(deployment, actor_id: str, role: str, skills: tuple[str, ...], log_id: str, work: Path,
                       title: str, extra_env: dict[str, str] | None = None) -> dict:
    """Prepare a producer session on the host: its workspace, its own home (so the user's own
    Claude Code and Codex settings never apply), its skills and its gateway credentials. The
    session itself runs as CLI processes (`agents/local.py`); its environment holds gateway tokens
    only."""
    store, config = deployment.store, deployment.config
    actor = store.data["actors"].get(actor_id, {})
    home = store.layout.homes / actor_id
    work.mkdir(parents=True, exist_ok=True)
    for folder in (".claude", ".codex"):
        (home / folder).mkdir(parents=True, exist_ok=True)
    # Where the session's CLI looks for skills: Claude Code in .claude/skills, Codex in .agents/skills.
    folder = ".agents/skills" if config.role(role).harness == "codex" else ".claude/skills"
    for skill in skills:
        # Refreshed on every start, so a continued session reads the current skills.
        target = work / folder / skill
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(Path(__file__).resolve().parents[1] / "resources/skills" / skill, target)
    compact = ({"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(config.sessions.autocompact_tokens)}
               if config.role(role).harness == "claude-code" and config.sessions.autocompact_tokens else {})
    env = {**compact, **deployment.model_env(role, log_id, local=True), **(extra_env or {}),
           "HOME": str(home), "USERPROFILE": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CODEX_HOME": str(home / ".codex")}
    if config.role(role).harness == "codex":
        (home / ".codex/config.toml").write_text(
            f'model = {json.dumps(config.role(role).model)}\nmodel_provider = "trajevo"\n'
            '[model_providers.trajevo]\nname = "TrajEvo gateway"\n'
            f'base_url = {json.dumps(env["OPENAI_BASE_URL"])}\nenv_key = "OPENAI_API_KEY"\nwire_api = "responses"\n', encoding="utf-8")
    write_json(store.layout.env / f"{actor_id}.json", env)
    actor.update(location="local", role=role, workspace=str(work), home=str(home), title=title, external=True)
    store.data["actors"][actor_id] = actor
    store.save()
    return actor
