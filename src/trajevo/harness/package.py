"""The self-built harness track: environments and tasks, checked before anything runs.

An environment is a directory a producer keeps in its workspace (`environment/` by default) and may
change at any time; every submission freezes the version it ran on:

    environment.json  servers (name, command, side: agent or user), seed, export, modes
    servers/, ...     the tool servers and whatever they need; Python 3 and its standard library
    system.md         optional: the agent's system prompt shared by the environment's tasks
    provided/         optional: shared helpers on the verifier's path
    selftest/<case>/  optional: tasks without an instruction, for `trajevo check --environment`

A task:

    task.json         mode (tool_calling | conversation) and optional settings, see TASK_FIELDS
    instruction.md    what the agent is told (tool_calling), or
    persona.md        who the simulated user is and what they want (conversation; private)
    system.md         optional: this task's system prompt, instead of the environment's
    seed/             its initial data
    solution.json     the reference: {"steps": [{"side", "tool", "arguments"}], "answer"}
    tests/verify.py   judges result.json and the exported state, with trajevo_verify
"""
from __future__ import annotations

from pathlib import Path
import re

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json

MODES = ("tool_calling", "conversation")
SIDES = ("agent", "user")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
TASK_FIELDS = ("mode", "tools", "max_tool_calls", "max_user_turns", "reasoning", "reasoning_effort", "skills", "end_tools",
               "difficulty", "language")


def argv(value: object, what: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(part, str) and part for part in value):
        raise ConfigError(f"{what} must be a command as a list of strings")
    return value


def relative(value: object, what: str) -> str:
    path = Path(value) if isinstance(value, str) and value else None
    if path is None or path.is_absolute() or path.drive or ".." in path.parts:
        raise ConfigError(f"{what} must be a path inside the environment")
    return path.as_posix()


def load_environment(package: Path) -> dict:
    """The environment's environment.json, checked."""
    if not (package / "environment.json").is_file():
        raise ConfigError(f"{package} has no environment.json")
    try:
        data = read_json(package / "environment.json")
    except ValueError as exc:
        raise ConfigError(f"environment.json: {exc}") from None
    if not isinstance(data, dict):
        raise ConfigError("environment.json must be an object")
    servers = data.get("servers")
    if not isinstance(servers, list) or not servers:
        raise ConfigError("environment.json needs at least one server")
    names = set()
    for server in servers:
        if not isinstance(server, dict) or not isinstance(server.get("name"), str) or not NAME.fullmatch(server["name"]) or server["name"] in names:
            raise ConfigError("each server needs a distinct short lowercase ASCII name")
        names.add(server["name"])
        argv(server.get("command"), f"server {server['name']}: command")
        if server.get("side", "agent") not in SIDES:
            raise ConfigError(f"server {server['name']}: side is agent or user")
    if not any(server.get("side", "agent") == "agent" for server in servers):
        raise ConfigError("environment.json needs a server on the agent side")
    for name in ("seed", "export"):
        if data.get(name) is not None:
            argv(data[name], name)
    modes = data.get("modes", list(MODES))
    if not isinstance(modes, list) or not modes or set(modes) - set(MODES):
        raise ConfigError(f"modes is a non-empty list of {', '.join(MODES)}")
    if (package / "Dockerfile").exists():
        raise ConfigError("an environment has no Dockerfile: it runs on the shared runtime image with Python 3 and its standard library")
    return {**data, "modes": modes}


def selftests(package: Path) -> list[Path]:
    root = package / "selftest"
    return sorted(path for path in root.iterdir() if (path / "solution.json").is_file()
                  and (path / "tests/verify.py").is_file()) if root.is_dir() else []


def load_solution(task: Path) -> dict:
    try:
        solution = read_json(task / "solution.json")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"solution.json: {exc}") from None
    steps = solution.get("steps") if isinstance(solution, dict) else None
    if not isinstance(steps, list) or not all(isinstance(step, dict) and isinstance(step.get("tool"), str) for step in steps):
        raise ConfigError('solution.json is {"steps": [{"side", "tool", "arguments"}], "answer": "..."}')
    return solution


def system_prompt(task: Path, environment: Path) -> str:
    for place in (task / "system.md", environment / "system.md"):
        if place.is_file() and place.read_text(encoding="utf-8").strip():
            return place.read_text(encoding="utf-8").strip()
    raise ConfigError("the agent needs a system prompt: system.md in the task or in its environment")


def load_task(task: Path, environment: Path, data: dict, config: Config) -> dict:
    """task.json, checked against the environment it runs on (`data` is its environment.json)."""
    try:
        settings = read_json(task / "task.json")
    except (OSError, ValueError) as exc:
        raise ConfigError(f"task.json: {exc}") from None
    if not isinstance(settings, dict):
        raise ConfigError("task.json must be an object")
    if unknown := sorted(set(settings) - set(TASK_FIELDS)):
        raise ConfigError(f"task.json: unknown fields {unknown}; it holds {', '.join(TASK_FIELDS)}")
    mode = settings.get("mode")
    if mode not in MODES:
        raise ConfigError(f"task.json: mode is one of {', '.join(MODES)}")
    if mode not in data["modes"]:
        raise ConfigError(f"task.json: the environment does not support mode {mode}")
    public = task / ("instruction.md" if mode == "tool_calling" else "persona.md")
    if not public.is_file() or not public.read_text(encoding="utf-8").strip():
        raise ConfigError(f"the task needs {public.name} for mode {mode}")
    if not (task / "tests/verify.py").is_file():
        raise ConfigError("the task needs tests/verify.py")
    for field, limit in (("max_tool_calls", config.harness.max_tool_calls), ("max_user_turns", config.harness.max_user_turns)):
        value = settings.get(field, limit)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= limit:
            raise ConfigError(f"task.json: {field} is a whole number from 1 to {limit}")
    if settings.get("reasoning", "on") not in ("on", "off"):
        raise ConfigError("task.json: reasoning is on or off")
    if settings.get("reasoning_effort") is not None:
        levels = config.harness.effort_levels()
        if settings["reasoning_effort"] not in levels:
            raise ConfigError(f"task.json: reasoning_effort is one of {', '.join(levels)} (the levels this run's model takes), "
                              "or left out for the model's default")
        if settings.get("reasoning") == "off":
            raise ConfigError("task.json: reasoning_effort needs reasoning on")
    skills = settings.get("skills") or []
    if not isinstance(skills, list) or not all(isinstance(skill, dict) and isinstance(skill.get("name"), str) for skill in skills):
        raise ConfigError('task.json: skills is a list of {"name", "description", "path"}')
    for skill in skills:
        relative(skill.get("path"), f"skill {skill['name']}")
        if not (environment / skill["path"]).is_file():
            raise ConfigError(f"skill {skill['name']}: {skill['path']} is not a file of the environment")
    for field in ("tools", "end_tools"):
        value = settings.get(field)
        if value is not None and (not isinstance(value, list) or not all(isinstance(name, str) and name for name in value)):
            raise ConfigError(f"task.json: {field} is a list of tool names")
    load_solution(task)
    return {**settings, "mode": mode, "system_prompt": system_prompt(task, environment)}


def check_tools(task: Path, settings: dict, tools: dict) -> None:
    """The task's tool names exist in its environment (as the environment listed them)."""
    names = {side: {tool["name"] for tool in tools.get(side, [])} for side in SIDES}
    if settings.get("tools"):
        if unknown := sorted(set(settings["tools"]) - names["agent"]):
            raise ConfigError(f"task.json: the environment has no agent tools {unknown}")
        names["agent"] = set(settings["tools"])
    if unknown := sorted(set(settings.get("end_tools") or ()) - names["agent"]):
        raise ConfigError(f"task.json: end_tools {unknown} are not among the agent's tools")
    for step in load_solution(task)["steps"]:
        side = step.get("side", "agent")
        if step["tool"] not in names.get(side, ()):
            raise ConfigError(f"solution.json: the {side} has no tool {step['tool']}")
