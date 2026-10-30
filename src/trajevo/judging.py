"""Running local agents with their prompt file, and the judges: shared by the scenario pipeline
(``trajevo run``) and the direction environments' calibration (``trajevo data``)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from trajevo.accept import check_grade, outcome_from_files
from trajevo.agent import fill, run_agent
from trajevo.config import Config, ConfigError
from trajevo.generate import DOCKERFILE, INSTRUCTION, MCP, RUBRIC, TASK_JSON, USER_SIM, WORKSPACE

log = logging.getLogger(__name__)

Check = Callable[[Path], list[str]]


class Agents:
    """Prompt files + retry-with-problems around ``run_agent``."""

    def __init__(self, config: Config, logs: Path) -> None:
        self.config, self.logs = config, logs

    def prompt(self, role: str, context: dict[str, Any], problems: list[str] | None = None) -> str:
        path = self.config.prompts_dir / f"{role}.md"
        if not path.is_file():
            raise ConfigError(f"prompt {path} is missing")
        lines = [path.read_text(encoding="utf-8").rstrip(), "", "---", "", "## 本次会话", ""]
        lines += [f"- {k}: {v}" for k, v in context.items()]
        if problems:
            lines += ["", "## 上一次的产出未通过检查，请修正后重新产出", "", *[f"- {p}" for p in problems]]
        return "\n".join(lines) + "\n"

    async def run(self, role: str, context: dict[str, Any], inputs: dict[str, Path], outputs: dict[str, Path],
                  check: Check | None = None, hint: str = "") -> dict[str, Any]:
        """Run ``role`` until its output passes ``check`` or the retries are used up."""
        problems: list[str] = []
        record: dict[str, Any] = {}
        for _ in range(self.config.pipeline.agent_retries + 1):
            record = await run_agent(self.config, role, self.prompt(role, context, problems), inputs, outputs,
                                     self.logs, check, hint=hint)
            if record["ok"]:
                break
            problems = record["problems"]
            log.info("%s %s: %s", role, hint, problems[:3])
        return record


async def judge(config: Config, agents: Agents, limit: asyncio.Semaphore, task_dir: Path, attempt_dir: Path,
                transcript: Path | None = None) -> dict[str, Any]:
    """Grade one attempt (``attempt_dir/out`` holds its final workspace and MCP state) with
    ``grading.n_judges`` judges; ``{"graded", "passed", "ratio", "scores", "weak_items"}``."""
    grades_dir = attempt_dir / "grades"
    inputs = {name: task_dir / name for name in (TASK_JSON, INSTRUCTION, RUBRIC, USER_SIM)
              if (task_dir / name).exists()}
    inputs.update({"transcript.md": transcript or attempt_dir / "transcript.md",
                   "initial_workspace": task_dir / WORKSPACE})
    if (attempt_dir / "out" / WORKSPACE).is_dir():
        inputs[WORKSPACE] = attempt_dir / "out" / WORKSPACE
    if (task_dir / MCP).is_dir():
        inputs["initial_mcp"] = task_dir / MCP
        if (attempt_dir / "out" / "mcp_state").is_dir():
            inputs["final_mcp"] = attempt_dir / "out" / "mcp_state"
    if (task_dir / "tests").is_dir():
        inputs["tests"] = task_dir / "tests"
    if config.grading.runtime_command:
        if (task_dir / DOCKERFILE).is_file():
            inputs[DOCKERFILE] = task_dir / DOCKERFILE
        inputs[RUNTIME_WRAPPER] = write_runtime_wrapper(config, attempt_dir / RUNTIME_WRAPPER)

    async def one(j: int) -> dict[str, Any]:
        async with limit:
            return await agents.run("judge", {"attempt": attempt_dir.name}, inputs,
                                    {"grade.json": grades_dir / f"judge-{j}.json"},
                                    lambda cwd: check_grade(cwd / "grade.json", task_dir / RUBRIC),
                                    hint=f"{task_dir.name}-{attempt_dir.name}-{j}")

    if grades_dir.exists():
        shutil.rmtree(grades_dir)
    records = await asyncio.gather(*(one(j) for j in range(config.grading.n_judges)))
    failed = [p for r in records if not r["ok"] for p in r["problems"]]
    if failed:
        return {"graded": False, "problems": failed[:5]}
    result, problems = outcome_from_files(task_dir / RUBRIC, sorted(grades_dir.glob("judge-*.json")),
                                          config.grading.pass_ratio)
    if result is None:
        return {"graded": False, "problems": problems}
    return {"graded": True, "passed": result.passed, "ratio": result.ratio, "scores": result.scores,
            "weak_items": list(result.weak_items)}


def grade_reasons(attempt_dir: Path) -> list[dict[str, Any]]:
    """The judges' scores with their reasons (for reports)."""
    out = []
    for path in sorted((attempt_dir / "grades").glob("judge-*.json")):
        try:
            out += [s for s in json.loads(path.read_text(encoding="utf-8")).get("scores", []) if isinstance(s, dict)]
        except (OSError, json.JSONDecodeError):
            continue
    return out


RUNTIME_WRAPPER = "run_in_runtime.py"
_WRAPPER = '''"""Run a command in the task's runtime (the environment its Dockerfile describes, offline),
with this directory as the working directory:

    python run_in_runtime.py <command> [args...]
"""
import json
import subprocess
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
dockerfile = here / "Dockerfile"
values = {{"{{dir}}": str(here), "{{dockerfile}}": str(dockerfile) if dockerfile.is_file() else ""}}
argv = json.loads({argv!r})
for key, value in values.items():
    argv = [arg.replace(key, value) for arg in argv]
if len(sys.argv) < 2:
    sys.exit(__doc__)
sys.exit(subprocess.run([*argv, "--", *sys.argv[1:]]).returncode)
'''


def write_runtime_wrapper(config: Config, path: Path) -> Path:
    """The judge's ``run_in_runtime.py``: grading.runtime_command with this machine's values
    filled in; ``{dir}`` / ``{dockerfile}`` are filled where the judge runs it."""
    variables = {"python": sys.executable, **config.template_vars, "dir": "{dir}", "dockerfile": "{dockerfile}"}
    argv = [fill(arg, variables) for arg in config.grading.runtime_command]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_WRAPPER.format(argv=json.dumps(argv)), encoding="utf-8")
    return path
