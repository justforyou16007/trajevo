"""Task package loader and lightweight static validator (replaces external `harbor lint`)."""
from __future__ import annotations

import json
from pathlib import Path
import tomllib

from ascendc_sandbox.models import TaskPackage


def load_task_package(task_dir: Path | str) -> TaskPackage:
    """Load a task directory (`task.toml`, `instruction.md`, `environment/`, `tests/`, optional
    `solution/` and `trajevo.json`)."""
    root = Path(task_dir).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"task directory does not exist: {root}")
    toml_path = root / "task.toml"
    data = tomllib.loads(toml_path.read_text(encoding="utf-8-sig")) if toml_path.is_file() else {}
    instruction_path = root / "instruction.md"
    instruction = instruction_path.read_text(encoding="utf-8") if instruction_path.is_file() else ""

    env_cfg = data.get("environment") or {}
    agent_cfg = data.get("agent") or {}
    verifier_cfg = data.get("verifier") or {}
    verifier_env = verifier_cfg.get("environment") or {}

    collect_cmds: list[tuple[str, float]] = []
    for entry in verifier_cfg.get("collect") or []:
        if isinstance(entry, dict) and entry.get("command"):
            collect_cmds.append((str(entry["command"]), float(entry.get("timeout_sec", 60.0))))

    meta: dict = {}
    meta_path = root / "trajevo.json"
    if meta_path.is_file():
        try:
            loaded = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                meta = loaded
        except ValueError:
            pass

    sol_dir = root / "solution"
    return TaskPackage(
        root=root,
        name=str(meta.get("operator") or root.name),
        instruction=instruction,
        environment_dir=root / "environment",
        tests_dir=root / "tests",
        solution_dir=sol_dir if sol_dir.is_dir() else None,
        docker_image=str(env_cfg.get("docker_image") or ""),
        verifier_image=str(verifier_env.get("docker_image") or env_cfg.get("docker_image") or ""),
        agent_timeout_sec=float(agent_cfg.get("timeout_sec", 7200.0)),
        verifier_timeout_sec=float(verifier_cfg.get("timeout_sec", 7200.0)),
        separate_verifier=str(verifier_cfg.get("environment_mode", "separate")).lower() == "separate",
        collect_commands=tuple(collect_cmds),
        artifacts=tuple(data.get("artifacts") or ()),
        metadata=meta,
    )


def lint_task_package(task_dir: Path | str) -> list[str]:
    """Static task package check (replaces `harbor lint`). Returns a list of human-readable
    problems, empty when valid."""
    root = Path(task_dir).expanduser().resolve()
    problems: list[str] = []
    if not root.is_dir():
        return [f"task directory does not exist: {root}"]
    toml_path = root / "task.toml"
    if not toml_path.is_file():
        problems.append("missing task.toml")
    else:
        try:
            tomllib.loads(toml_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            problems.append(f"invalid task.toml: {exc}")
    if not (root / "instruction.md").is_file() or not (root / "instruction.md").read_text(encoding="utf-8").strip():
        problems.append("missing or empty instruction.md")
    if not (root / "environment").is_dir():
        problems.append("missing environment/ directory")
    if not (root / "tests/test.sh").is_file():
        problems.append("missing tests/test.sh")
    return problems
