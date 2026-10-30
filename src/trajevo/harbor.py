"""Tasks in the Harbor layout (the format of terminal-bench / SkillsBench tasks), as the direction
environments write them, and their conversion to the internal task format the checks, the
handoff and the judges work on.

```
<task>/                            (directory name: lowercase letters, digits, '-')
  task.toml        [task] name/description; [metadata] mode = "single"|"multi", max_turns (multi),
                   language, workdir_name, difficulty, modality, [[metadata.data_sources]];
                   [agent] timeout_sec; [environment] cpus / memory_mb …
  instruction.md   the request (the first turn of a dialogue)
  rubric.json      criteria with score ranges (TrajEvo's judges; never handed off)
  user_sim.md      mode "multi" only: the simulated user's script
  environment/
    Dockerfile     optional: the runtime only (FROM ubuntu:24.04|22.04, packages); never COPYs task files
    workspace/     the agent's working directory (copied to <prefix>/<workdir_name>/)
    skills/<name>/SKILL.md (+ scripts/)    optional
    mcp/servers.json (+ servers, data, files/)  optional; the agent reaches it only through tools
  solution/
    solve.sh       the reference solution: run in the task's runtime with the working directory as
                   cwd ($WORKDIR), $MCP_DIR the MCP directory, $SOLUTION_DIR this directory
    transcript.md  optional (multi-turn): what the agent would say, for the judge
  tests/           optional deterministic checks the judges may run in the runtime
```

``[[metadata.data_sources]]``: one table per real file in the task — ``file`` (below
``environment/``, e.g. ``workspace/data/q3.xlsx``), ``material`` (the collected file it comes
from, below ``materials/``), ``use`` (``as_is`` | ``excerpt``), ``source``, ``license``,
``modified``. The code checks every declared material is really in the task.
"""

from __future__ import annotations

import json
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

from trajevo.fsutil import FILE, copy_tree, read_json, walk_tree, write_json
from trajevo.generate import (
    DOCKERFILE,
    INSTRUCTION,
    MCP,
    RUBRIC,
    SKILLS,
    TASK_JSON,
    USER_SIM,
    WORKSPACE,
    mcp_servers,
)

TASK_TOML, ENVIRONMENT, SOLUTION, TESTS = "task.toml", "environment", "solution", "tests"
SOLVE = f"{SOLUTION}/solve.sh"
SOLUTION_TRANSCRIPT = f"{SOLUTION}/transcript.md"
TASK_NAME = r"^[a-z0-9][a-z0-9-]{1,47}$"
ENV_PARTS = {DOCKERFILE, WORKSPACE, SKILLS, MCP}
TOP_LEVEL = {TASK_TOML, INSTRUCTION, RUBRIC, USER_SIM, ENVIRONMENT, SOLUTION, TESTS, "README.md", "DATA_SOURCES.md",
             "status.json"}
REAL_USES = ("as_is", "excerpt")


def load_toml(task_dir: Path) -> dict[str, Any]:
    return tomllib.loads((task_dir / TASK_TOML).read_bytes().decode("utf-8-sig"))


def metadata(task_dir: Path) -> dict[str, Any]:
    meta = load_toml(task_dir).get("metadata") or {}
    return meta if isinstance(meta, dict) else {}


def data_sources(task_dir: Path) -> list[dict[str, Any]]:
    rows = metadata(task_dir).get("data_sources") or []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def layout_problems(task_dir: Path, name: str | None = None) -> list[str]:
    """The Harbor layout itself; the task's content is checked on its internal form. ``name``:
    the task's name when ``task_dir`` is a copy under another name."""
    name = name or task_dir.name
    if not re.match(TASK_NAME, name):
        return [f"task directory name {name!r}: use lowercase letters, digits and '-' (2-48 characters)"]
    problems = []
    try:
        toml = load_toml(task_dir)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return [f"{TASK_TOML} is missing or not valid TOML: {exc}"]
    meta = toml.get("metadata")
    if not isinstance(meta, dict):
        problems.append(f"{TASK_TOML} needs a [metadata] table (mode, workdir_name, data_sources …)")
    stray = sorted(p.name for p in task_dir.iterdir() if p.name not in TOP_LEVEL)
    if stray:
        problems.append(f"unexpected entries at the task root {stray[:5]}: data goes to {ENVIRONMENT}/{WORKSPACE}/, "
                        f"notes to README.md")
    env = task_dir / ENVIRONMENT
    if not env.is_dir():
        problems.append(f"{ENVIRONMENT}/ is missing (it holds {WORKSPACE}/ and the optional Dockerfile, skills/, mcp/)")
    else:
        stray = sorted(p.name for p in env.iterdir() if p.name not in ENV_PARTS)
        if stray:
            problems.append(f"{ENVIRONMENT}/ may only hold {sorted(ENV_PARTS)}; move {stray[:5]} into "
                            f"{ENVIRONMENT}/{WORKSPACE}/ (what the agent sees) or {ENVIRONMENT}/{MCP}/")
    solve = task_dir / SOLVE
    if not solve.is_file() or not solve.read_text(encoding="utf-8", errors="replace").strip():
        problems.append(f"{SOLVE} is missing: every task needs a reference solution that reaches the rubric's "
                        "full score when run in the task's runtime")
    return problems


def internal_spec(task_dir: Path, task_id: str) -> dict[str, Any]:
    """task.json of the internal form, from task.toml [metadata]."""
    meta = metadata(task_dir)
    spec: dict[str, Any] = {"id": task_id, "mode": meta.get("mode"), "language": meta.get("language"),
                            "workdir_name": meta.get("workdir_name"), "notes": str(meta.get("notes") or "")}
    if meta.get("max_turns") is not None:
        spec["max_turns"] = meta.get("max_turns")
    spec["data_sources"] = [{k: v for k, v in row.items()} for row in data_sources(task_dir)]
    return {k: v for k, v in spec.items() if v is not None}


def stage(task_dir: Path, out: Path, task_id: str) -> Path:
    """The internal form of a Harbor task (``generate``'s layout) in ``out``, plus its solution/
    and tests/; ``out`` is replaced."""
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    write_json(out / TASK_JSON, internal_spec(task_dir, task_id))
    for name in (INSTRUCTION, RUBRIC, USER_SIM):
        if (task_dir / name).is_file():
            shutil.copyfile(task_dir / name, out / name)
    env = task_dir / ENVIRONMENT
    if (env / DOCKERFILE).is_file():
        shutil.copyfile(env / DOCKERFILE, out / DOCKERFILE)
    for name in (WORKSPACE, SKILLS, MCP):
        if (env / name).is_dir():
            copy_tree(env / name, out / name)
    (out / WORKSPACE).mkdir(exist_ok=True)
    for name in (SOLUTION, TESTS):
        if (task_dir / name).is_dir():
            copy_tree(task_dir / name, out / name)
    return out


def material_uses(task_dir: Path) -> list[dict[str, Any]]:
    """The declared real files as ``material_usage`` input: [{"file": <material>, "use"}]."""
    return [{"file": str(row["material"]).strip("/"), "use": row.get("use", "as_is")}
            for row in data_sources(task_dir)
            if row.get("material") and row.get("use", "as_is") in REAL_USES]


def source_problems(task_dir: Path, materials: Path) -> list[str]:
    """Every data source names a file of the task and, for real files, an existing material."""
    problems = []
    for n, row in enumerate(data_sources(task_dir), 1):
        target = str(row.get("file") or "")
        if not target or not (task_dir / ENVIRONMENT / target).exists():
            problems.append(f"data_sources #{n}: file {target!r} is not in {ENVIRONMENT}/ (write it as "
                            f"'{WORKSPACE}/…' or '{MCP}/files/…')")
        material = str(row.get("material") or "")
        if material and not (materials / material.strip("/")).exists():
            problems.append(f"data_sources #{n}: material {material!r} is not in materials/")
        if row.get("use", "as_is") not in (*REAL_USES, "generated"):
            problems.append(f"data_sources #{n}: use must be as_is, excerpt or generated")
    return problems


# --- export as a Harbor task ------------------------------------------------------------------


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(str(k))} = {_toml_value(v)}" for k, v in value.items()) + "}"
    return json.dumps(str(value), ensure_ascii=False)


def dump_toml(data: dict[str, Any], prefix: str = "") -> str:
    """A small TOML writer: scalars, arrays, tables and arrays of tables."""
    lines: list[str] = []
    scalars = {k: v for k, v in data.items() if not isinstance(v, dict)
               and not (isinstance(v, list) and v and all(isinstance(x, dict) for x in v))}
    for key, value in scalars.items():
        lines.append(f"{key} = {_toml_value(value)}")
    for key, value in data.items():
        if key in scalars:
            continue
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            lines += ["", f"[{name}]", dump_toml(value, f"{name}.")]
        else:
            for row in value:
                lines += ["", f"[[{name}]]", dump_toml(row, f"{name}.")]
    return "\n".join(line for line in lines if line is not None).strip("\n")


REWARDKIT = "harbor-rewardkit==0.2.*"
_TEST_SH = f"""#!/bin/bash
# The rubric as a Reward Kit judge (tests/rubric.toml): every item is a numeric criterion from 0
# to its max_score, weighted by max_score, so the reward is TrajEvo's score ratio. Needs the
# judge's API key in the verifier environment (task.toml [verifier.env]).
uvx --python '>=3.12,<3.14' --from '{REWARDKIT}' rewardkit /tests
"""


def rubric_toml(rubric: dict[str, Any], workdir: str, judge: str = "claude-code") -> str:
    """rubric.json as a Reward Kit judge TOML: an agent judge that may inspect the final working
    directory, one numeric criterion per item (0..max_score, weight max_score)."""
    data: dict[str, Any] = {
        "judge": {"judge": judge, "cwd": workdir, "timeout": 900},
        "criterion": [{"id": str(item["id"]), "description": str(item["criterion"])
                       + (f"\nScoring guide: {item['guide']}" if item.get("guide") else ""),
                       "type": "numeric", "min": 0.0, "max": float(item.get("max_score", 5)),
                       "weight": float(item.get("max_score", 5))}
                      for item in rubric.get("items", [])],
        "scoring": {"aggregation": "weighted-mean"},
    }
    return dump_toml(data) + "\n"


def export_task(task_dir: Path, staged: Path, out: Path, workdir_prefix: str = "/workspace") -> Path:
    """A Harbor task directory (``harbor run -p``): the authored files, an environment/Dockerfile
    that puts the working directory, skills and MCP files where the task expects them,
    [[environment.mcp_servers]], and tests/ (the author's checks, plus the rubric as a Reward Kit
    judge when there is no tests/test.sh). user_sim.md stays out (TrajEvo's simulator)."""
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    spec = read_json(staged / TASK_JSON)
    workdir = f"{workdir_prefix.rstrip('/')}/{spec.get('workdir_name') or 'work'}"
    toml = load_toml(task_dir)
    environment = dict(toml.get("environment") or {})
    environment.setdefault("network_mode", "no-network")
    environment["workdir"] = workdir
    lines = [(staged / DOCKERFILE).read_text(encoding="utf-8").rstrip() if (staged / DOCKERFILE).is_file()
             else "FROM ubuntu:24.04"]
    lines += [f"COPY {WORKSPACE}/ {workdir}/", f"WORKDIR {workdir}"]
    if (staged / SKILLS).is_dir():
        lines.append(f"COPY {SKILLS}/ /opt/trajevo/skills/")
        environment["skills_dir"] = "/opt/trajevo/skills"
    if (staged / MCP).is_dir():
        lines.append(f"COPY {MCP}/ /opt/trajevo/mcp/")
        values = {"mcp_dir": "/opt/trajevo/mcp", "workdir": workdir}
        environment["mcp_servers"] = [
            {"name": name, "transport": "stdio", "command": server.get("command", ""),
             "args": [re.sub(r"\{(mcp_dir|workdir)\}", lambda m: values[m.group(1)], str(a))
                      for a in server.get("args") or []]}
            for name, server in mcp_servers(staged).items()]
    toml["environment"] = environment
    (out / TASK_TOML).write_text(dump_toml(toml) + "\n", encoding="utf-8")
    shutil.copyfile(staged / INSTRUCTION, out / INSTRUCTION)
    env = out / ENVIRONMENT
    env.mkdir()
    (env / DOCKERFILE).write_text("\n".join(lines) + "\n", encoding="utf-8")
    for name in (WORKSPACE, SKILLS, MCP):
        if (staged / name).is_dir():
            copy_tree(staged / name, env / name)
    for name in (SOLUTION, TESTS):
        if (task_dir / name).is_dir():
            copy_tree(task_dir / name, out / name)
    if (out / SOLUTION_TRANSCRIPT).exists():
        (out / SOLUTION_TRANSCRIPT).unlink()
    # the verifier is always the calibrated rubric; the author's own checks are kept beside it
    # (tests/checks/) for the judge to run, never in its place
    tests = out / TESTS
    if tests.is_dir():
        authored = [p for p in tests.iterdir()]
        (tests / "checks").mkdir()
        for p in authored:
            shutil.move(str(p), str(tests / "checks" / p.name))
    tests.mkdir(exist_ok=True)
    (tests / "test.sh").write_text(_TEST_SH, encoding="utf-8", newline="\n")
    (tests / "rubric.toml").write_text(rubric_toml(read_json(staged / RUBRIC), workdir), encoding="utf-8")
    sources = data_sources(task_dir)
    if sources:
        rows = ["| file | source | license | modified |", "|---|---|---|---|"]
        rows += [f"| {r.get('file', '')} | {r.get('source', '')} | {r.get('license', '')} | {r.get('modified', '')} |"
                 for r in sources]
        (out / "DATA_SOURCES.md").write_text("# Data sources\n\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return out


def task_files(task_dir: Path) -> list[str]:
    """Every regular file of a task, relative (for snapshots and reports)."""
    return [rel for rel, _, kind in walk_tree(task_dir) if kind == FILE]
