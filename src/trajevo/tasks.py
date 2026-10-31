"""Native Harbor tasks: metadata, public execution handoff and deterministic checks."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from trajevo.config import DEFAULT_HARNESS_FILES
from trajevo.fsutil import FILE, copy_tree, find_named, iter_jsonl, read_json, safe_relative, walk_tree, write_json
from trajevo.leakage import containment, shingles

TASK_TOML, INSTRUCTION, WORKSPACE, SKILLS, MCP, USER_SIM, DOCKERFILE = (
    "task.toml", "instruction.md", "environment/workspace", "environment/skills", "environment/mcp",
    "user_sim.md", "environment/Dockerfile")
MCP_SERVERS = "environment/mcp/servers.json"
HANDOFF = "handoff.json"
TASK_ID = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
WORKDIR_NAME = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
# server names a harness refuses to load (claude-code: "workspace is a reserved MCP server name")
RESERVED_MCP_NAMES = frozenset({"workspace"})
MCP_NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$"


class TaskSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: str = Field(pattern=TASK_ID)
    mode: Literal["single", "multi"]
    max_turns: int | None = Field(default=None, ge=1, le=50)  # multi: the agent's turns at most
    language: str | None = None
    workdir_name: str = Field(default="work", pattern=WORKDIR_NAME)  # what the agent sees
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
    data = tomllib.loads((task_dir / TASK_TOML).read_text(encoding="utf-8-sig"))
    return TaskSpec.model_validate({**data.get("metadata", {}), "id": data.get("task", {}).get("name", task_dir.name).split("/")[-1]})


def runtime_workdir(task: Path) -> str:
    data = tomllib.loads((task / TASK_TOML).read_text(encoding="utf-8-sig"))
    value = str((data.get("environment") or {}).get("workdir") or f"/workspace/{load_spec(task).workdir_name}")
    parts = PurePosixPath(value).parts
    if not value.startswith("/") or ".." in parts or len(parts) < 2 or any(
        value == p or value.startswith(p + "/") for p in ("/tests", "/logs", "/check", "/opt/trajevo")
    ):
        raise ValueError("environment.workdir must be an absolute task workspace path outside reserved directories")
    return value


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""


def check_env(task_dir: Path, harness_files: Iterable[str] = DEFAULT_HARNESS_FILES,
) -> list[str]:
    """Problems with a native Harbor task (empty list = valid)."""
    problems: list[str] = []
    try:
        spec = load_spec(task_dir)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return [f"{TASK_TOML} is missing or not valid TOML: {exc}"]
    except ValidationError as exc:
        return [f"{TASK_TOML}: {'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}" for e in exc.errors()]
    try:
        runtime_workdir(task_dir)
    except ValueError as exc:
        problems.append(str(exc))
    instruction = _text(task_dir / INSTRUCTION)
    try:
        (task_dir / INSTRUCTION).read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        problems.append(f"{INSTRUCTION} must be UTF-8")
    if not instruction.strip():
        problems.append(f"{INSTRUCTION} is missing or empty")
    if not (task_dir / "tests/test.sh").is_file():
        problems.append("tests/test.sh is required: author the verifier with create-task / rewardkit")
    if not (task_dir / "solution/solve.sh").is_file():
        problems.append("solution/solve.sh is required")
    has_sim = bool(_text(task_dir / USER_SIM).strip())
    if spec.mode == "multi" and not has_sim:
        problems.append(f"a multi-turn task needs {USER_SIM}")
    if spec.mode == "single" and (task_dir / USER_SIM).exists():
        problems.append(f"{USER_SIM} belongs to multi-turn tasks only")
    problems += _skills_problems(task_dir / SKILLS)
    problems += _mcp_problems(task_dir)
    for top in ("environment",):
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
    """The task is of the wanted type (a scenario or a feedback scenario): single/multi turn,
    skills / MCP present exactly when asked for (None: either is fine), and where its files come
    from written down when it works on files."""
    problems = []
    spec = load_spec(task_dir)
    if wanted.get("mode") in ("single", "multi") and spec.mode != wanted["mode"]:
        problems.append(f"the tasks here are {wanted['mode']}-turn, {TASK_TOML} says {spec.mode}")
    has_skills = (task_dir / SKILLS).is_dir() and any((task_dir / SKILLS).iterdir())
    has_mcp = (task_dir / MCP).is_dir()
    for name, flag, present in (("skills", wanted.get("with_skills"), has_skills),
                                ("MCP tools", wanted.get("with_mcp"), has_mcp)):
        if flag is True and not present:
            problems.append(f"the tasks here come with {name}: create them for this task")
        if flag is False and present:
            problems.append(f"the tasks here come without {name}: remove them")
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
            detail = root / "runtime.stderr.log"
            stderr = detail.read_text(encoding="utf-8", errors="replace").strip()[-1600:] if detail.is_file() else ""
            return [f"the MCP check did not run (exit code {code})" + (f": {stderr}" if stderr else "")]
    problems = []
    for name, record in result.items():
        if record.get("error"):
            problems.append(f"MCP server {name!r} {record['error']}")
        elif not record.get("tools"):
            problems.append(f"MCP server {name!r} did not answer initialize + tools/list with its tools "
                            f"(stderr: {record.get('stderr', '')!r})")
    return problems


def _task_files(task_dir: Path) -> list[tuple[str, Path]]:
    return [(f"environment/{rel}", path) for rel, path, kind in walk_tree(task_dir / "environment") if kind == FILE]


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
        candidates = [(name, path) for name, path in files if not item.get("target") or name == item["target"]]
        allowed = {name for name, _ in candidates}
        record["matched"] = sorted(name for name, d in digests.items() if name in allowed and d in source_digests)
        if not record["matched"] and use == "excerpt":
            texts = [file_text_of(p) for p in sources]
            source_grams = set().union(*(shingles(t, 8) for t in texts if t)) if any(texts) else set()
            for name, path in candidates:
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


def _component_files(root: Path, prefix: str) -> dict[str, str]:
    return {f"{prefix}{rel}": hashlib.sha256(path.read_bytes()).hexdigest()
            for rel, path, kind in walk_tree(root) if kind == FILE}


def handoff(task_dir: Path, out: Path, handoff_id: str) -> dict[str, Any]:
    """Write the handoff dir for the execution side; returns handoff.json."""
    spec = load_spec(task_dir)
    WORKSPACE, SKILLS, MCP, DOCKERFILE = "workspace", "skills", "mcp", "Dockerfile"
    source_dir = task_dir
    task_dir = task_dir / "environment"
    if out.exists():
        if any(out.iterdir()) and not (out / HANDOFF).is_file():
            raise FileExistsError(f"{out} is not empty and holds no {HANDOFF}: refusing to replace it")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    workdir_name = spec.workdir_name
    components: list[dict[str, Any]] = [
        {"kind": "instruction", "path": INSTRUCTION, "use": "the first user turn, sent verbatim"},
        {"kind": "workspace", "path": f"{WORKSPACE}/", "place": f"<prefix>/{workdir_name}/",
         "use": "copied as is; the agent's working directory"},
    ]
    shutil.copyfile(source_dir / INSTRUCTION, out / INSTRUCTION)
    if (task_dir / WORKSPACE).is_dir():
        copy_tree(task_dir / WORKSPACE, out / WORKSPACE)
    else:
        (out / WORKSPACE).mkdir()
    files = {INSTRUCTION: hashlib.sha256((out / INSTRUCTION).read_bytes()).hexdigest(),
             **_component_files(out / WORKSPACE, f"{WORKSPACE}/")}
    # Docker may COPY arbitrary public environment assets, but never MCP's private data.
    copy_tree(task_dir, out / "build_context", exclude=("mcp",))
    files.update(_component_files(out / "build_context", "build_context/"))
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
        for name, server in mcp_servers(source_dir).items():
            components.append({"kind": "mcp", "name": name, "path": f"{MCP}/", "launch": server,
                               "use": "start before the agent and give the agent its connection config; "
                                      "{mcp_dir} / {workdir} are absolute paths of mcp/ and the working dir"})
        files.update(_component_files(out / MCP, f"{MCP}/"))
    if (source_dir / USER_SIM).is_file():
        shutil.copyfile(source_dir / USER_SIM, out / USER_SIM)
        components.append({"kind": "user_sim", "path": USER_SIM,
                           "use": "for the simulated user only; never shown to the agent"})
        files[USER_SIM] = hashlib.sha256((out / USER_SIM).read_bytes()).hexdigest()
    manifest = {
        "handoff_id": handoff_id,
        "workdir": runtime_workdir(source_dir),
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
