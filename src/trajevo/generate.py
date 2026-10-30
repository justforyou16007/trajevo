"""Generating data: the three generation layers, the environment format and the handoff.

Layers (each one fills a few fields, so every step can be checked and fanned out in parallel):

1. scenarios  ``scenarios.jsonl``        domain, capability, mode, tools, runtime, rationale
2. variants   ``variants/<scenario>.jsonl``  situation, persona, materials, challenge, difficulty
3. tasks      ``tasks/<task>/``          the complete environment:

```
<task>/
  task.json        {"id", "mode": "single"|"multi", "max_turns" (multi), "language"?,
                    "scenario_id"?, "variant_id"?, "workdir_name"?}
  instruction.md   the request (the first turn of a dialogue); paths relative to the working dir
  rubric.json      criteria with score ranges (stays local, never handed off)
  Dockerfile       optional: the runtime only (packages, tools); never COPYs task files
  workspace/       everything copied into the execution environment, at <prefix>/<workdir_name>/
  skills/<name>/SKILL.md (+ scripts/)   optional: installed into the harness's skills dir
  mcp/servers.json (+ server files)     optional: started by the execution side before the agent
  user_sim.md      mode "multi" only: the simulated user's script (for the simulator, not the agent)
```

Ids of scenarios and variants are assigned by code (``s01``, ``s01-v2``); the task of a variant
has the variant's id. ``workdir_name`` is the neutral name of the working directory the agent
sees (internal ids never reach the execution side). In ``mcp/servers.json``
(``{"mcpServers": {name: {command, args, env}}}``) the execution side replaces ``{mcp_dir}`` and
``{workdir}`` with absolute paths.

``handoff`` writes what the execution side gets, organised by component (handoff.json lists
each one with where it goes or how it is started); rubric.json and local files never go.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from trajevo.config import DEFAULT_HARNESS_FILES
from trajevo.fsutil import FILE, copy_tree, find_named, iter_jsonl, read_json, safe_relative, walk_tree, write_json
from trajevo.leakage import containment, shingles

TASK_JSON, INSTRUCTION, RUBRIC, WORKSPACE, SKILLS, MCP, USER_SIM, DOCKERFILE = (
    "task.json", "instruction.md", "rubric.json", "workspace", "skills", "mcp", "user_sim.md", "Dockerfile")
MCP_SERVERS = "mcp/servers.json"
HANDOFF = "handoff.json"
TASK_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
WORKDIR_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
# server names a harness refuses to load (claude-code: "workspace is a reserved MCP server name")
RESERVED_MCP_NAMES = frozenset({"workspace"})
MCP_NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$"
DUPLICATE_CONTAINMENT = 0.6  # a description sharing this much with a sibling is a near-duplicate


class _File(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


def file_problems(path: Path, model: type[BaseModel]) -> list[str]:
    if not path.is_file():
        return [f"{path.name} was not written"]
    try:
        model.model_validate(read_json(path))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{path.name} is not valid JSON: {exc}"]
    except ValidationError as exc:
        return [f"{path.name}: {'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()]
    return []


def _row_problems(rows: list[Any], model: type[BaseModel], label: str) -> list[str]:
    problems = []
    for n, row in enumerate(rows, 1):
        try:
            model.model_validate(row)
        except ValidationError as exc:
            error = exc.errors()[0]
            problems.append(f"{label} line {n}: {'.'.join(str(p) for p in error['loc']) or '<row>'}: {error['msg']}")
    return problems


def _read_rows(path: Path) -> tuple[list[Any], list[str]]:
    try:
        return list(iter_jsonl(path)), []
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [], [f"{path.name} is missing or not JSON lines: {exc}"]


def near_duplicates(texts: list[str], n: int = 5, threshold: float = DUPLICATE_CONTAINMENT) -> list[tuple[int, int]]:
    """Pairs (i, j), i < j, whose descriptions mostly repeat each other."""
    grams = [shingles(t, n) for t in texts]
    return [(i, j) for i in range(len(texts)) for j in range(i + 1, len(texts))
            if max(containment(grams[i], grams[j]), containment(grams[j], grams[i])) >= threshold]


# --- layer 1: scenarios ------------------------------------------------------------------------------

MATERIAL_KINDS = ("data", "document", "code", "media", "reference")
WORK_KINDS = frozenset({"data", "document", "code", "media"})  # real files a task can work on


class Scenario(_File):
    domain: str = Field(min_length=1)
    capability: str = Field(min_length=1)  # what the model must learn to do (from the feedback)
    mode: Literal["single", "multi"]
    with_skills: bool  # tasks of this scenario come with skills (which ones: the builder decides)
    with_mcp: bool  # tasks of this scenario come with MCP tools (which ones: the builder decides)
    substrate: Literal["files", "tools", "mixed"]  # does the agent work on real files, tools, or both
    modality: list[str] = Field(min_length=1)  # data types, e.g. ["spreadsheet", "pdf", "source-code"]
    runtime: str = ""  # what the runtime needs beyond the base image (packages, services)
    rationale: str = Field(min_length=1)  # which part of the feedback this answers


def check_scenarios(path: Path, limit: int, min_file_share: float = 0.0) -> list[str]:
    rows, problems = _read_rows(path)
    if problems:
        return problems
    problems = _row_problems(rows, Scenario, path.name)
    if not rows:
        problems.append(f"{path.name} lists no scenario")
    if len(rows) > limit:
        problems.append(f"{path.name} lists {len(rows)} scenarios, at most {limit} allowed")
    if not problems:
        file_based = sum(r["substrate"] in ("files", "mixed") for r in rows)
        if file_based < min_file_share * len(rows) - 1e-9:
            problems.append(f"{path.name}: {file_based} of {len(rows)} scenarios work on real files (substrate files "
                            f"or mixed); at least {min_file_share:.0%} must")
        texts = [f"{r['domain']} {r['capability']}" for r in rows]
        problems += [f"{path.name}: lines {i + 1} and {j + 1} describe nearly the same scenario"
                     for i, j in near_duplicates(texts)]
    return problems


def scenario_ids(rows: list[Any]) -> list[str]:
    return [f"s{k:02d}" for k in range(1, len(rows) + 1)]


# --- layer 2: variants --------------------------------------------------------------------------------


class MaterialUse(_File):
    file: str = Field(min_length=1)  # path relative to the materials dir (file or directory)
    use: Literal["as_is", "excerpt", "reference"]  # copied whole / an unchanged part / only read


class Variant(_File):
    situation: str = Field(min_length=1)  # the concrete situation the request comes from
    persona: str = Field(min_length=1)  # who asks, and how
    materials: list[MaterialUse] = Field(default_factory=list)
    challenge: str = Field(min_length=1)  # what makes it hard
    difficulty: str = Field(min_length=1)


def _listed(rel: str, allowed: dict[str, str]) -> str | None:
    """The kind of the screened entry ``rel`` is (or lies below), or None."""
    parts = rel.split("/")
    for k in range(len(parts), 0, -1):
        kind = allowed.get("/".join(parts[:k]))
        if kind is not None:
            return kind
    return None


def check_variants(path: Path, limit: int, materials: Path, allowed: dict[str, str],
                   substrate: str = "tools") -> list[str]:
    """``allowed``: screened materials (relative path -> kind). A variant may select one of them or
    anything below one; in a files / mixed scenario it must use at least one real file whole or in
    part (``as_is`` / ``excerpt``), and only data / document / code / media can be used that way."""
    rows, problems = _read_rows(path)
    if problems:
        return problems
    problems = _row_problems(rows, Variant, path.name)
    if not rows:
        problems.append(f"{path.name} lists no variant")
    if len(rows) > limit:
        problems.append(f"{path.name} lists {len(rows)} variants, at most {limit} allowed")
    if problems:
        return problems
    work_available = any(kind in WORK_KINDS for kind in allowed.values())
    for n, row in enumerate(rows, 1):
        used = 0
        for item in row.get("materials") or []:
            rel, use = item["file"], item["use"]
            try:
                rel = safe_relative(rel)
            except ValueError:
                problems.append(f"{path.name} line {n}: material {rel!r} is not a relative path")
                continue
            kind = _listed(rel, allowed)
            if kind is None or not (materials / rel).exists():
                problems.append(f"{path.name} line {n}: material {rel!r} is not available")
            elif use != "reference" and kind not in WORK_KINDS:
                problems.append(f"{path.name} line {n}: material {rel!r} is {kind!r}, it can only be used as reference")
            elif use != "reference":
                used += 1
        if substrate in ("files", "mixed") and not used and work_available:
            problems.append(f"{path.name} line {n}: a {substrate} scenario needs at least one real file used as_is or "
                            "excerpt (kind data / document / code / media)")
    texts = [f"{r['situation']} {r['challenge']}" for r in rows]
    problems += [f"{path.name}: lines {i + 1} and {j + 1} describe nearly the same variant"
                 for i, j in near_duplicates(texts)]
    return problems


def variant_ids(scenario_id: str, rows: list[Any]) -> list[str]:
    return [f"{scenario_id}-v{k}" for k in range(1, len(rows) + 1)]


# --- layer 3: the environment ------------------------------------------------------------------------


class Criterion(_File):
    id: str = Field(min_length=1)
    criterion: str = Field(min_length=1)
    max_score: int = Field(default=5, ge=1)
    guide: str = ""  # how to score it, e.g. "5 = fully correct; 3 = right but misses X; 0 = not done"


class Rubric(_File):
    items: list[Criterion] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Rubric:
        ids = [i.id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("rubric item ids must be unique")
        return self

    @property
    def max_total(self) -> int:
        return sum(i.max_score for i in self.items)


def check_rubric(path: Path) -> list[str]:
    return file_problems(path, Rubric)


class TaskSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str = Field(pattern=TASK_ID)
    mode: Literal["single", "multi"]
    max_turns: int | None = Field(default=None, ge=1, le=50)  # multi: the agent's turns at most
    language: str | None = None
    scenario_id: str | None = None
    variant_id: str | None = None
    workdir_name: str | None = Field(default=None, pattern=WORKDIR_NAME)  # what the agent sees
    # where each workspace file comes from: {"file", "source", "license"?, "modified"?}
    data_sources: list[dict[str, Any]] = Field(default_factory=list)
    notes: str = ""

    @model_validator(mode="after")
    def _turns(self) -> TaskSpec:
        if self.mode == "multi" and self.max_turns is None:
            raise ValueError("a multi-turn task needs max_turns")
        if self.mode == "single" and self.max_turns not in (None, 1):
            raise ValueError("a single-turn task has one turn")
        return self


class McpServer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="allow")

    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)


def load_spec(task_dir: Path) -> TaskSpec:
    return TaskSpec.model_validate(read_json(task_dir / TASK_JSON))


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""


_COPY = re.compile(r"^\s*(COPY|ADD)\s+(.*)$", re.I | re.M)


def _dockerfile_problems(path: Path) -> list[str]:
    if not path.exists():
        return []
    if not path.is_file():
        return [f"{DOCKERFILE} must be a file"]
    problems = []
    for match in _COPY.finditer(_text(path)):
        sources = [a for a in match.group(2).split() if not a.startswith("--")]
        from_stage = "--from=" in match.group(2)
        local = [s for s in sources[:-1] if not re.match(r"^[a-z]+://", s)]
        if local and not from_stage:
            problems.append(f"{DOCKERFILE} must not {match.group(1).upper()} task files ({local[:3]}): "
                            f"{WORKSPACE}/ is copied by the execution side")
    return problems


def check_env(task_dir: Path, harness_files: Iterable[str] = DEFAULT_HARNESS_FILES,
              expected_id: str | None = None) -> list[str]:
    """Problems with a built task (empty list = valid). The id must equal ``expected_id``
    (default: the directory name)."""
    problems: list[str] = []
    try:
        spec = load_spec(task_dir)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{TASK_JSON} is missing or not UTF-8 JSON: {exc}"]
    except ValidationError as exc:
        return [f"{TASK_JSON}: {'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()]
    expected_id = expected_id or task_dir.name
    if spec.id != expected_id:
        problems.append(f"{TASK_JSON} id {spec.id!r} is not {expected_id!r}")
    instruction = _text(task_dir / INSTRUCTION)
    try:
        (task_dir / INSTRUCTION).read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        problems.append(f"{INSTRUCTION} must be UTF-8")
    if not instruction.strip():
        problems.append(f"{INSTRUCTION} is missing or empty")
    elif spec.id in instruction:
        problems.append(f"{INSTRUCTION} mentions the internal task id {spec.id!r}")
    problems += check_rubric(task_dir / RUBRIC)
    if not (task_dir / WORKSPACE).is_dir():
        problems.append(f"{WORKSPACE}/ is missing")
    has_sim = bool(_text(task_dir / USER_SIM).strip())
    if spec.mode == "multi" and not has_sim:
        problems.append(f"a multi-turn task needs {USER_SIM}")
    if spec.mode == "single" and (task_dir / USER_SIM).exists():
        problems.append(f"{USER_SIM} belongs to multi-turn tasks only")
    problems += _dockerfile_problems(task_dir / DOCKERFILE)
    problems += _skills_problems(task_dir / SKILLS)
    problems += _mcp_problems(task_dir)
    for top in (WORKSPACE, SKILLS, MCP):
        links = [rel for rel, _, kind in walk_tree(task_dir / top) if kind != FILE]
        if links:
            problems.append(f"{top}/ may only hold regular files (links / special files: {links[:5]})")
        for rel, _, _ in walk_tree(task_dir / top):
            try:
                safe_relative(rel)
            except ValueError:
                problems.append(f"{top}/{rel!r} is not a portable file name")
    found = find_named(task_dir / WORKSPACE, harness_files)
    if found:
        problems.append(f"{WORKSPACE}/ holds harness instruction/config files the agent would load: {found[:5]}")
    return problems


def _skills_problems(root: Path) -> list[str]:
    if not root.exists():
        return []
    problems = []
    for skill in sorted(p for p in root.iterdir()):
        if not skill.is_dir():
            problems.append(f"{SKILLS}/{skill.name} is not a skill directory")
        elif not (skill / "SKILL.md").is_file():
            problems.append(f"{SKILLS}/{skill.name} has no SKILL.md")
    return problems


def type_problems(task_dir: Path, wanted: dict[str, Any]) -> list[str]:
    """The task is of the wanted type (a scenario or a feedback direction): single/multi turn,
    skills / MCP present exactly when asked for (None: either is fine), and where its files come
    from written down when it works on files."""
    problems = []
    spec = load_spec(task_dir)
    if wanted.get("mode") in ("single", "multi") and spec.mode != wanted["mode"]:
        problems.append(f"the tasks here are {wanted['mode']}-turn, {TASK_JSON} says {spec.mode}")
    has_skills = (task_dir / SKILLS).is_dir() and any((task_dir / SKILLS).iterdir())
    has_mcp = (task_dir / MCP).is_dir()
    for name, flag, present in (("skills", wanted.get("with_skills"), has_skills),
                                ("MCP tools", wanted.get("with_mcp"), has_mcp)):
        if flag is True and not present:
            problems.append(f"the tasks here come with {name}: create them for this task")
        if flag is False and present:
            problems.append(f"the tasks here come without {name}: remove them")
    if wanted.get("substrate") in ("files", "mixed") and not spec.data_sources:
        problems.append(f"{TASK_JSON} needs data_sources: where each workspace file comes from "
                        '([{"file", "source", "license", "modified"}])')
    return problems


def mcp_servers(task_dir: Path) -> dict[str, Any]:
    data = json.loads((task_dir / MCP_SERVERS).read_bytes().decode("utf-8-sig"))
    return data.get("mcpServers", data) if isinstance(data, dict) else {}


def _mcp_problems(task_dir: Path) -> list[str]:
    if not (task_dir / MCP).exists():
        return []
    try:
        servers = mcp_servers(task_dir)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{MCP_SERVERS} is missing or not UTF-8 JSON: {exc}"]
    if not isinstance(servers, dict) or not servers:
        return [f"{MCP_SERVERS} must map server names to {{command, args, env}}"]
    problems = []
    for name, server in servers.items():
        if name.casefold() in RESERVED_MCP_NAMES:
            problems.append(f"{MCP_SERVERS}: {name!r} is a reserved MCP server name (the harness will not load it): "
                            "use a name of your own, e.g. the company or system name")
        elif not re.match(MCP_NAME, name):
            problems.append(f"{MCP_SERVERS}: server name {name!r} must be letters, digits, '-' or '_'")
        try:
            McpServer.model_validate(server)
        except ValidationError as exc:
            problems.append(f"{MCP_SERVERS}: {name}: {exc.errors()[0]['msg']}")
    return problems


SMOKE_SCRIPT = r'''"""MCP smoke check (TrajEvo): start each server of servers.json, ask initialize + tools/list."""
import json, os, re, subprocess, sys
root = os.path.dirname(os.path.abspath(__file__))
mcp_dir, workdir = os.path.join(root, "mcp"), os.path.join(root, "work")
values = {"mcp_dir": mcp_dir, "workdir": workdir}
def fill(v):
    if isinstance(v, str):
        return re.sub(r"\{(mcp_dir|workdir)\}", lambda m: values[m.group(1)], v)
    if isinstance(v, list):
        return [fill(x) for x in v]
    if isinstance(v, dict):
        return {k: fill(x) for k, x in v.items()}
    return v
data = json.load(open(os.path.join(mcp_dir, "servers.json"), encoding="utf-8-sig"))
servers = data.get("mcpServers", data)
stdin = "".join(json.dumps(r) + "\n" for r in json.loads(sys.argv[1]))
out = {}
for name, server in servers.items():
    spec = fill(server)
    command = sys.executable if spec.get("command") in ("python", "python3") else spec.get("command")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": root, **{str(k): str(v) for k, v in (spec.get("env") or {}).items()}}
    for key in ("SYSTEMROOT", "TEMP", "TMP"):
        if key in os.environ:
            env.setdefault(key, os.environ[key])
    try:
        proc = subprocess.run([command, *spec.get("args", [])], input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=float(sys.argv[2]),
                              cwd=workdir if os.path.isdir(workdir) else root, env=env)
        stdout, stderr = proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = ""
    except OSError as exc:
        out[name] = {"error": f"could not be started: {exc}"}
        continue
    tools = None
    for line in stdout.splitlines():
        try:
            reply = json.loads(line)
        except ValueError:
            continue
        if isinstance(reply, dict) and reply.get("id") == 2:
            tools = (reply.get("result") or {}).get("tools")
    out[name] = {"tools": len(tools or []), "stderr": (stderr or "").strip()[-300:]}
open(os.path.join(root, "smoke.json"), "w", encoding="utf-8").write(json.dumps(out))
'''
_SMOKE_REQUESTS = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "trajevo-check", "version": "1"}}},
                   {"jsonrpc": "2.0", "method": "notifications/initialized"},
                   {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]

# runs ``argv`` (the smoke script and its arguments) with the given directory as cwd; returns the exit code
SmokeRunner = Callable[[Path, list[str]], int]


def mcp_smoke(task_dir: Path, timeout_s: float = 30, runner: SmokeRunner | None = None) -> list[str]:
    """Start every MCP server on a copy of the task and ask it for its tools (MCP initialize +
    tools/list over stdio). The servers are code from the task's author: ``runner`` runs the
    check in the task's runtime (e.g. offline in its container); without it the check runs on
    this machine with a minimal environment (PATH only, no credentials)."""
    if not (task_dir / MCP_SERVERS).is_file():
        return []
    import subprocess
    import sys
    import tempfile

    with tempfile.TemporaryDirectory(prefix="trajevo-mcp-") as tmp:
        root = Path(tmp)
        copy_tree(task_dir / MCP, root / "mcp")
        if (task_dir / WORKSPACE).is_dir():
            copy_tree(task_dir / WORKSPACE, root / "work")
        (root / "smoke.py").write_text(SMOKE_SCRIPT, encoding="utf-8")
        argv = ["smoke.py", json.dumps(_SMOKE_REQUESTS), str(timeout_s)]
        if runner is not None:
            code = runner(root, ["python3", *argv])
        else:
            env = {k: v for k, v in __import__("os").environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")}
            code = subprocess.run([sys.executable, *argv], cwd=root, env=env, capture_output=True,
                                  timeout=timeout_s * 4 + 30).returncode
        try:
            result = json.loads((root / "smoke.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return [f"the MCP check did not run (exit code {code})"]
    problems = []
    for name, record in result.items():
        if record.get("error"):
            problems.append(f"MCP server {name!r} {record['error']}")
        elif not record.get("tools"):
            problems.append(f"MCP server {name!r} did not answer initialize + tools/list with its tools "
                            f"(stderr: {record.get('stderr', '')!r})")
    return problems


# --- materials in the task ------------------------------------------------------------------------------


def _task_files(task_dir: Path) -> list[tuple[str, Path]]:
    out = [(f"{WORKSPACE}/{rel}", path) for rel, path, kind in walk_tree(task_dir / WORKSPACE) if kind == FILE]
    out += [(f"{MCP}/files/{rel}", path) for rel, path, kind in walk_tree(task_dir / MCP / "files") if kind == FILE]
    return out


def _source_files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    return [p for _, p, kind in walk_tree(path) if kind == FILE]


def _canonical(data: bytes) -> bytes:
    """Line endings and trailing whitespace do not count (git / editors change them)."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip().encode("utf-8")


def material_usage(task_dir: Path, materials: Path, uses: list[dict[str, Any]], excerpt_share: float = 0.5,
                   max_bytes: int = 64 * 1024 * 1024) -> list[dict[str, Any]]:
    """For each material used ``as_is`` / ``excerpt``: whether it really is in the task.

    as_is: a task file (workspace/ or mcp/files/) equal to a file of the material (line endings
    aside). excerpt: a task file at least ``excerpt_share`` of whose 8-grams come from the material
    (text), or whose bytes are a part of a material file (binary)."""
    files = _task_files(task_dir)
    digests = {name: hashlib.sha256(_canonical(path.read_bytes())).hexdigest()
               for name, path in files if path.stat().st_size <= max_bytes}
    out = []
    for item in uses:
        use, rel = item["use"], item["file"]
        if use == "reference":
            continue
        sources = [p for p in _source_files(materials / rel) if p.stat().st_size <= max_bytes]
        record: dict[str, Any] = {"file": rel, "use": use, "ok": False, "matched": []}
        source_digests = {hashlib.sha256(_canonical(p.read_bytes())).hexdigest() for p in sources}
        record["matched"] = sorted(name for name, d in digests.items() if d in source_digests)
        if not record["matched"] and use == "excerpt":
            texts = [file_text_of(p) for p in sources]
            source_grams = set().union(*(shingles(t, 8) for t in texts if t)) if any(texts) else set()
            for name, path in files:
                text = file_text_of(path)
                if text and source_grams:
                    share = containment(shingles(text, 8), source_grams)
                    if share >= excerpt_share:
                        record["matched"].append(name)
                        record["share"] = round(max(share, record.get("share", 0)), 3)
                elif not text and path.stat().st_size <= max_bytes:
                    data = path.read_bytes()
                    if len(data) >= 64 and any(data in p.read_bytes() for p in sources):
                        record["matched"].append(name)
        record["ok"] = bool(record["matched"])
        out.append(record)
    return out


def file_text_of(path: Path) -> str:
    from trajevo.leakage import file_text

    text, _ = file_text(path, 64 * 1024 * 1024)
    return text or ""


def usage_problems(usage: list[dict[str, Any]]) -> list[str]:
    return [f"material {u['file']!r} was selected as {u['use']} but no task file (workspace/ or mcp/files/) "
            f"{'is a copy of it' if u['use'] == 'as_is' else 'is an unchanged part of it'}: put the real file in "
            "the task instead of rewriting or regenerating it" for u in usage if not u["ok"]]


# --- handoff -------------------------------------------------------------------------------------------


def _component_files(root: Path, prefix: str) -> dict[str, str]:
    return {f"{prefix}{rel}": hashlib.sha256(path.read_bytes()).hexdigest()
            for rel, path, kind in walk_tree(root) if kind == FILE}


def handoff(task_dir: Path, out: Path, handoff_id: str) -> dict[str, Any]:
    """Write the handoff dir for the execution side; returns handoff.json."""
    spec = load_spec(task_dir)
    if out.exists():
        if any(out.iterdir()) and not (out / HANDOFF).is_file():
            raise FileExistsError(f"{out} is not empty and holds no {HANDOFF}: refusing to replace it")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    workdir_name = spec.workdir_name or f"work-{secrets.token_hex(4)}"
    components: list[dict[str, Any]] = [
        {"kind": "instruction", "path": INSTRUCTION, "use": "the first user turn, sent verbatim"},
        {"kind": "workspace", "path": f"{WORKSPACE}/", "place": f"<prefix>/{workdir_name}/",
         "use": "copied as is; the agent's working directory"},
    ]
    shutil.copyfile(task_dir / INSTRUCTION, out / INSTRUCTION)
    copy_tree(task_dir / WORKSPACE, out / WORKSPACE)
    files = {INSTRUCTION: hashlib.sha256((out / INSTRUCTION).read_bytes()).hexdigest(),
             **_component_files(out / WORKSPACE, f"{WORKSPACE}/")}
    if (task_dir / DOCKERFILE).is_file():
        shutil.copyfile(task_dir / DOCKERFILE, out / DOCKERFILE)
        components.append({"kind": "dockerfile", "path": DOCKERFILE,
                           "use": "build the runtime; task files are not in it (they come from workspace/)"})
        files[DOCKERFILE] = hashlib.sha256((out / DOCKERFILE).read_bytes()).hexdigest()
    if (task_dir / SKILLS).is_dir():
        for skill in sorted(p for p in (task_dir / SKILLS).iterdir() if p.is_dir()):
            copy_tree(skill, out / SKILLS / skill.name)
            components.append({"kind": "skill", "name": skill.name, "path": f"{SKILLS}/{skill.name}/",
                               "place": "the harness's skills directory"})
        files.update(_component_files(out / SKILLS, f"{SKILLS}/"))
    if (task_dir / MCP).is_dir():
        copy_tree(task_dir / MCP, out / MCP)
        for name, server in mcp_servers(task_dir).items():
            components.append({"kind": "mcp", "name": name, "path": f"{MCP}/", "launch": server,
                               "use": "start before the agent and give the agent its connection config; "
                                      "{mcp_dir} / {workdir} are absolute paths of mcp/ and the working dir"})
        files.update(_component_files(out / MCP, f"{MCP}/"))
    if (task_dir / USER_SIM).is_file():
        shutil.copyfile(task_dir / USER_SIM, out / USER_SIM)
        components.append({"kind": "user_sim", "path": USER_SIM,
                           "use": "for the simulated user only; never shown to the agent"})
        files[USER_SIM] = hashlib.sha256((out / USER_SIM).read_bytes()).hexdigest()
    manifest = {
        "handoff_id": handoff_id,
        "mode": spec.mode,
        "max_turns": spec.max_turns or 1,
        "language": spec.language,
        "workdir_name": workdir_name,
        "components": components,
        "files": files,
        "return": {"gateway.jsonl": "every model call through the recording gateway (kind agent / sim)",
                   "workspace/": "the working directory after the run",
                   "mcp_state/": "the mcp/ directory after the run (when the task has MCP servers)",
                   "result.json": '{"status": "ok"|"timeout"|"error", "agent", "turns", "done", "workdir"}'},
    }
    write_json(out / HANDOFF, manifest)
    return manifest
