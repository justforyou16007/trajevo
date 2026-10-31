"""Run the authored Harbor verifier against a private copy of an execution's final state.

The verifier writes /logs/verifier/reward.json: {score, passed, checks?}, or a standard
Harbor reward.txt (strict success is exactly 1). Execution failures never become scored zeros.
"""
from __future__ import annotations

import json
import asyncio
import math
import os
import shutil
import sys
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from trajevo.agent import host_env, minimal_env, render_template, run_process
from trajevo.config import CliTemplate, Config, ConfigError
from trajevo.fsutil import copy_tree, read_json, remove_tree, write_json
from trajevo.tasks import DOCKERFILE, MCP, WORKSPACE, load_spec, runtime_workdir


def read_reward(logs: Path) -> dict[str, Any]:
    details = logs / "reward-details.json"
    if details.is_file():
        def errors(value: object) -> bool:
            if isinstance(value, dict):
                return any(bool(v) if k in ("error", "errors") else errors(v) for k, v in value.items())
            return any(errors(v) for v in value) if isinstance(value, list) else False
        if errors(read_json(details)):
            raise ValueError("Reward Kit reported a verifier/judge error; see reward-details.json")
    path = logs / "reward.json"
    if path.is_file():
        data = read_json(path)
        if not isinstance(data, dict) or not data:
            raise ValueError("reward.json must be a nonempty object")
        if "passed" in data:
            if not isinstance(data["passed"], bool):
                raise ValueError("passed must be a boolean")
            score, passed, checks = data.get("score"), data["passed"], data.get("checks", [])
        else:
            # Native Harbor/Reward Kit dimensions: full credit is strict success;
            # a task may provide a separate binary completion dimension.
            if "score" in data or any(isinstance(v, bool) or not isinstance(v, (int, float))
                                      or not math.isfinite(v) or not 0 <= v <= 1 for v in data.values()):
                raise ValueError("native reward dimensions must be finite numeric values in [0,1]")
            score = data.get("partial_credit", data.get("reward", sum(data.values()) / len(data)))
            strict = data.get("task_completed_correctly")
            if strict is not None and strict not in (0, 1):
                raise ValueError("task_completed_correctly must be binary")
            passed = strict == 1 if strict is not None else all(v == 1 for v in data.values())
            checks = [{"id": k, "passed": v == 1, "score": v} for k, v in data.items()]
        if not isinstance(checks, list) or any(not isinstance(c, dict) or not isinstance(c.get("passed"), bool)
                                               for c in checks):
            raise ValueError("checks must be a list of objects with boolean passed")
    else:
        score = float((logs / "reward.txt").read_text(encoding="utf-8").strip())
        passed, checks = score == 1.0, []
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 1:
        raise ValueError("score must be finite and in [0, 1]")
    return {"graded": True, "ratio": float(score), "passed": passed, "checks": checks,
            "weak_items": [str(c.get("id", i)) for i, c in enumerate(checks) if not c["passed"]]}


def bash_path() -> str:
    # Windows' system bash can be WSL, which cannot consume Windows paths. Prefer Git Bash.
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            path = Path(git).resolve().parent.parent / "bin/bash.exe"
            if path.is_file():
                return str(path)
        for base in (os.environ.get("PROGRAMFILES", "C:/Program Files"), "C:/Program Files"):
            path = Path(base) / "Git/bin/bash.exe"
            if path.is_file():
                return str(path)
    path = shutil.which("bash")
    if not path:
        raise ConfigError("bash is required to run tests/test.sh")
    return path


async def verify(config: Config, task: Path, attempt: Path) -> dict[str, Any]:
    bundle = attempt / "verification"
    if bundle.exists():
        remove_tree(bundle)
    bundle.mkdir(parents=True)
    for source, target in ((task / "tests", "tests"), (task / "environment", "environment"),
                           (task / WORKSPACE, "initial_workspace"), (attempt / "out/workspace", "workspace"),
                           (task / MCP, "initial_mcp"), (attempt / "out/mcp_state", "final_mcp")):
        if source.is_dir():
            copy_tree(source, bundle / target)
    for name in ("workspace", "initial_workspace", "initial_mcp", "final_mcp", "logs/verifier"):
        (bundle / name).mkdir(parents=True, exist_ok=True)
    transcript = attempt / "transcript.md"
    (bundle / "transcript.md").write_text(transcript.read_text(encoding="utf-8") if transcript.is_file() else "",
                                         encoding="utf-8")
    spec = load_spec(task)
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8-sig"))
    workdir = runtime_workdir(task)
    values = {"python": sys.executable, **config.template_vars, "dir": str(bundle.resolve()),
              "dockerfile": str((task / DOCKERFILE).resolve()) if (task / DOCKERFILE).is_file() else ""}
    if config.execution.runtime_command:
        judge = bool((data.get("metadata") or {}).get("verifier_model")) or any(
            "[judge]" in p.read_text(encoding="utf-8", errors="replace") for p in (task / "tests").rglob("*.toml"))
        if judge and not config.model:
            raise ConfigError("a model-using verifier requires the top-level model")
        argv = config.execution.runtime_command + ["--verifier", "--workdir", str(workdir)]
        if judge:
            argv += ["--model", config.model or ""]
        argv += ["--", "bash", "/tests/test.sh"]
        invocation = render_template(CliTemplate(argv=argv, stdin=False), values, None)
        cwd, env = bundle, host_env(config, config.executor.env_passthrough)
    elif config.execution.local_verifier:
        # Trusted tests only. Feed script on stdin: this also avoids Windows shell path escaping.
        invocation = render_template(CliTemplate(argv=[bash_path()], stdin=True), {},
                                     (bundle / "tests/test.sh").read_text(encoding="utf-8"))
        cwd = bundle / "workspace"
        env = {**minimal_env(), "WORKDIR": cwd.resolve().as_posix(), "PYTHON": Path(sys.executable).as_posix(),
               "TESTS_DIR": (bundle / "tests").resolve().as_posix(),
               "VERIFIER_LOG_DIR": (bundle / "logs/verifier").resolve().as_posix(),
               "MCP_DIR": (bundle / "final_mcp").resolve().as_posix(),
               "INITIAL_WORKSPACE": (bundle / "initial_workspace").resolve().as_posix(),
               "INITIAL_MCP": (bundle / "initial_mcp").resolve().as_posix(),
               "TRANSCRIPT": (bundle / "transcript.md").resolve().as_posix()}
    else:
        raise ConfigError("isolated verification requires executor.backend: docker (local_verifier is for trusted tests only)")
    try:
        process = await run_process(invocation, cwd, config.executor.timeout_s, attempt / "verify.stdout.log",
                                    attempt / "verify.stderr.log", env)
    finally:
        if config.execution.runtime_command:
            cleanup = render_template(CliTemplate(argv=config.execution.runtime_command + ["--cleanup"], stdin=False), values, None)
            await asyncio.shield(run_process(cleanup, bundle, 60, attempt / "verify-cleanup.stdout.log",
                                            attempt / "verify-cleanup.stderr.log", env))
    if process.returncode != 0 or process.timed_out:
        error_log = attempt / "verify.stderr.log"
        detail = error_log.read_text(encoding="utf-8", errors="replace")[-1200:] if error_log.is_file() else ""
        return {"graded": False, "problems": [f"verifier failed (exit {process.returncode}, timeout={process.timed_out}): {detail}"]}
    try:
        result = read_reward(bundle / "logs/verifier")
    except (OSError, ValueError, TypeError) as exc:
        return {"graded": False, "problems": [f"invalid or missing verifier result: {exc}"]}
    write_json(attempt / "verification.json", result)
    return result
