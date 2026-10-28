"""``trajevo spawn``: isolated claude-code sessions. No stage semantics live here.

Every session gets a scratch dir outside run_root, a private claude config dir (settings +
the role's skills only), a private HOME and TEMP, a minimal environment, and a gateway key
bound to one endpoint. The sandbox must not sit below a git repo or a directory with
CLAUDE.md files, because claude-code reads those upwards from its cwd.

Teacher sessions (one shot): only the declared inputs are copied in; declared outputs are
copied back after the checks pass; ``<dest>/.trajevo/<role>-<attempt>.spawn.json`` records
input and output digests (the export gate uses it to tie grades to a rollout); new skills
go to the staging area, which is never assembled.

Rollout sessions (student / strong, possibly multi-turn): a *session handle* — one scratch
dir, HOME, config dir and key reused by every turn (``--resume`` needs the same cwd and
config dir), one time budget for the student's turns of the whole dialogue, a lock against
concurrent turns. The first turn always sends the task's instruction.md; every turn records
the digest of what it sent, so export can tie each user message to its source. One rollout
directory per attempt: a retry uses a new rollout id.

The gateway key is registered with the session's model: the gateway pins every request to
it, so harness side traffic (small/fast or sub-agent model aliases) is served by the same
model as the main conversation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from trajevo.check import SKILL_META, check_skill
from trajevo.config import LIBRARY_SKILLS, Config, ConfigError
from trajevo.gateway import GatewayAdmin
from trajevo.procs import ProcessResult, fill, minimal_env, render_template, run_process
from trajevo.storage import (
    FILE,
    LockError,
    copy_tree,
    file_digest,
    file_lock,
    find_named,
    find_symlinks,
    read_json,
    remove_tree,
    safe_relative,
    text_digest,
    tree_digest,
    walk_tree,
    write_json,
)

log = logging.getLogger(__name__)

PLACEHOLDER_TOKEN = "trajevo-placeholder"  # the gateway swaps in the real credential
SESSION_FILE = "session.json"
SESSION_LOCK = ".session.lock"
TASK_MANIFEST_COPY = ".bundle.json"  # written by `trajevo bundle unpack` (task version)
SCRATCH_TOKEN_BYTES = 16
STAGING, APPROVED = "staging", "approved"
SKILLS_NEW = "skills_new"
_PROJECT_MEMORY = ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md", ".git")


class SpawnError(RuntimeError):
    pass


def safe_id(text: str, limit: int = 48) -> str:
    """Filesystem/URL-safe id. Whenever text had to be changed, a hash keeps ids distinct."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-") or "x"
    if cleaned == text and len(cleaned) <= limit:
        return cleaned
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{cleaned[: max(1, limit - 9)].rstrip('-')}-{digest}"


def admin_client(config: Config) -> GatewayAdmin:
    return GatewayAdmin(config.gateway.admin, os.environ.get(config.gateway.admin_token_env, ""))


# --- scratch -------------------------------------------------------------------------


def sandbox_problems(config: Config) -> list[str]:
    """claude-code reads CLAUDE.md (and git context) from its cwd upwards, and managed policy
    files from fixed system paths: none of them may exist, or the operator's (or the
    machine's) instructions and settings end up in sessions and SFT data."""
    if not config.sandbox_check:
        return []
    found = []
    path = config.sandbox_root.resolve()
    for directory in (path, *path.parents):
        found.extend(str(directory / name) for name in _PROJECT_MEMORY if (directory / name).exists())
    problems = [f"sandbox_root is below {f}; move sandbox_root outside any git repo / CLAUDE.md tree" for f in found]
    problems += [f"managed policy file {p} applies to every session (remove it or run sessions where it is absent)"
                 for p in config.managed_policy_paths if p.exists()]
    return problems


def _check_sandbox(config: Config) -> None:
    problems = sandbox_problems(config)
    if problems:
        raise ConfigError(problems[0])


def _private_dir(path: Path) -> Path:
    """Enterable but not listable (POSIX), so sibling scratch dirs cannot be discovered."""
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path, 0o711)
    return path


def scratch_dir(config: Config, kind: str, name: str) -> Path:
    parent = _private_dir(_private_dir(config.sandbox_root) / kind)
    path = parent / f"{safe_id(name, limit=40)}-{secrets.token_hex(SCRATCH_TOKEN_BYTES)}"
    path.mkdir()
    for sub in ("home", "tmp"):
        (path / sub).mkdir()
    return path


def sweep_sandbox(config: Config) -> int:
    """Remove scratch dirs left behind by crashed runs (untouched for ``sandbox_max_age_h``)."""
    root = config.sandbox_root
    if not root.exists():
        return 0
    cutoff = time.time() - config.sandbox_max_age_h * 3600
    removed = 0
    for kind_dir in (p for p in root.iterdir() if p.is_dir()):
        for entry in (p for p in kind_dir.iterdir() if p.is_dir()):
            if entry.stat().st_mtime < cutoff:
                if remove_tree(entry):
                    removed += 1
                else:
                    log.warning("could not remove abandoned scratch dir %s", entry)
    return removed


def _copy_in(src: Path, dst: Path, exclude: tuple[str, ...] = ()) -> list[str]:
    """Copy a file or tree; returns what could not be copied. ``exclude``: names to leave out."""
    if src.is_dir() and not src.is_symlink():
        return copy_tree(src, dst, exclude)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst, follow_symlinks=False)
    return []


def _digest(path: Path) -> str:
    return tree_digest(path) if path.is_dir() else file_digest(path)


# --- skills --------------------------------------------------------------------------


def skill_digest(skill: Path) -> str:
    """Content of a skill: everything that gets assembled, i.e. all but ``_meta.json``."""
    digest = hashlib.sha256()
    for rel, path, kind in walk_tree(skill):
        if rel == SKILL_META:
            continue
        digest.update(f"{kind}:{rel}\n".encode())
        if kind == FILE:
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _approved(skill: Path) -> str | None:
    """None if the library skill was approved by review and is unchanged since; else why not."""
    meta_path = skill / SKILL_META
    if not meta_path.exists():
        return "no _meta.json"
    meta = read_json(meta_path)
    if (meta.get("review") or {}).get("decision") != "approve":
        return "not approved by review"
    if meta.get("sha256") != skill_digest(skill):
        return "changed after approval"
    return None


def _skill_sources(config: Config) -> tuple[dict[str, Path], dict[str, Path]]:
    """(repository skills, approved library skills). The staging area is never a source."""
    def children(root: Path | None) -> dict[str, Path]:
        if root is None or not root.is_dir():
            return {}
        return {p.name: p for p in sorted(root.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))}

    library = children(config.skills.library_root / APPROVED) if config.skills.library_root else {}
    for name, path in list(library.items()):
        problem = _approved(path)
        if problem:
            log.warning("skipping library skill %s: %s", name, problem)
            library.pop(name)
    return children(config.skills.repo_dir), library


def assemble_skills(config: Config, role: str) -> dict[str, Path]:
    wanted = config.require_role(role).skills
    repo, library = _skill_sources(config)
    chosen: dict[str, Path] = {}
    for name in wanted:
        if name == LIBRARY_SKILLS:
            for lib_name, path in library.items():
                chosen.setdefault(lib_name, path)
        elif name in repo:
            chosen[name] = repo[name]
        elif name in library:
            chosen[name] = library[name]
        else:
            raise ConfigError(f"roles.{role}.skills: {name!r} not found (or not approved)")
    for name, path in chosen.items():
        problems = check_skill(path)
        if problems:
            raise SpawnError(f"skill {name} is invalid: {problems}")
    return chosen


def stage_new_skills(config: Config, work: Path, origin: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Move ``skills_new/*`` from a successful session into the staging area for review."""
    new_root = work / SKILLS_NEW
    if not new_root.is_dir():
        return [], []
    library = config.skills.library_root
    if library is None:
        return [], ["skills.library_root is not configured; new skills were discarded"]
    staged, problems = [], []
    with file_lock(library / ".lock", wait_s=60, stale_s=600):
        existing = sum(len(list((library / a).iterdir())) for a in (STAGING, APPROVED) if (library / a).is_dir())
        for skill in sorted(p for p in new_root.iterdir() if p.is_dir()):
            issues = check_skill(skill, config.skills.max_skill_bytes)
            if issues:
                problems.extend(issues)
                continue
            if existing >= config.skills.max_entries:
                problems.append(f"{skill.name}: skills library is full ({config.skills.max_entries} entries)")
                continue
            sha = skill_digest(skill)
            target = library / STAGING / f"{safe_id(skill.name)}-{sha[:12]}"
            if target.exists():
                continue  # identical content already waiting for review
            copy_tree(skill, target)
            write_json(target / SKILL_META, {"name": skill.name, "sha256": sha, "staged_at": time.time(), **origin})
            staged.append(target.name)
            existing += 1
    return staged, problems


# --- settings / environment -------------------------------------------------------------


def _compaction_env(config: Config, window: int, compact_at: int, model: str) -> dict[str, str]:
    values = {"context_window": str(window), "compact_at_tokens": str(compact_at), "model": model}
    return {k: fill(v, values) for k, v in config.require_environment().compaction_env.items()}


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """``extra`` merged into ``base`` (nested dicts merged, lists concatenated)."""
    out = dict(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = [*out[k], *v]
        else:
            out[k] = v
    return out


def _write_claude_config(
    work: Path, config: Config, endpoint: str, key: str, model: str, extra_env: dict[str, str],
    skills: dict[str, Path], extra_settings: dict[str, Any] | None = None,
) -> tuple[Path, Path, dict[str, str]]:
    """Private claude config dir: settings.json (placeholder token) + assembled skills only.

    ``extra_settings`` (from the role / harness config, e.g. tool deny rules) is merged in;
    the gateway connection in ``env`` always wins."""
    config_dir = work / "claude"
    config_dir.mkdir()
    env = {
        "ANTHROPIC_BASE_URL": f"{config.gateway.url}/r/{endpoint}/{key}",
        "ANTHROPIC_AUTH_TOKEN": PLACEHOLDER_TOKEN,
        "ANTHROPIC_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        **extra_env,
    }
    settings_file = config_dir / "settings.json"
    settings = _merge(dict(extra_settings or {}), {"model": model})
    settings["env"] = {**(settings.get("env") or {}), **env}
    write_json(settings_file, settings)
    for name, src in skills.items():
        copy_tree(src, config_dir / "skills" / name)
    return config_dir, settings_file, env


def _process_env(config: Config, work: Path, config_dir: Path, passthrough: list[str],
                 settings_env: dict[str, str]) -> dict[str, str]:
    environment = config.require_environment()
    env = minimal_env(passthrough)
    for name in environment.home_env_vars:
        env[name] = str(work / "home")
    for name in ("TEMP", "TMP", "TMPDIR"):
        env[name] = str(work / "tmp")
    env[environment.claude_config_dir_env] = str(config_dir)
    env.update(settings_env)
    return env


def parse_cli_result(stdout_path: Path) -> dict[str, Any]:
    """claude ``-p --output-format json`` prints one result object; take the last JSON dict."""
    if not stdout_path.exists():
        return {}
    text = stdout_path.read_text(encoding="utf-8", errors="replace").strip()
    for chunk in [text, *reversed(text.splitlines())]:
        try:
            data = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _variables(config: Config, cwd: Path, settings_file: Path, extra: dict[str, str]) -> dict[str, str]:
    return {"python": sys.executable, **config.template_vars, "cwd": str(cwd),
            "settings_file": str(settings_file), **extra}


def _names(values: list[str], label: str) -> list[str]:
    try:
        return [safe_relative(v) for v in values]
    except ValueError as exc:
        raise SpawnError(f"{label}: {exc}") from exc


# --- teacher sessions -------------------------------------------------------------------


async def run_teacher(
    config: Config,
    role: str,
    prompt: str,
    inputs: dict[str, Path],
    outputs: list[str],
    dest: Path,
    checks: list[Callable[[Path], list[str]]],
    optional_outputs: list[str] | None = None,
    hint: str = "",
    origin: dict[str, Any] | None = None,
    admin: GatewayAdmin | None = None,
) -> dict[str, Any]:
    """One teacher attempt. Retrying with the reported problems is the caller's decision."""
    role_cfg = config.require_role(role)
    config.require_environment()
    _check_sandbox(config)
    input_names = _names(list(inputs), "--input")
    outputs = _names(outputs, "--output")
    optional_outputs = _names(optional_outputs or [], "--optional-output")
    admin = admin or admin_client(config)
    skills = assemble_skills(config, role)
    sweep_sandbox(config)
    work = scratch_dir(config, "teacher", f"{role}-{hint}")
    cwd = work / "work"
    cwd.mkdir()
    attempt = f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    key = f"t-{safe_id(role, 24)}-{safe_id(hint or 'x', 32)}-{secrets.token_hex(8)}"
    meta_dir = dest / ".trajevo"
    model = role_cfg.model or config.endpoints[role_cfg.endpoint].model
    try:
        excluded: dict[str, list[str]] = {}
        for name, src in zip(input_names, inputs.values()):
            if not src.exists():
                raise SpawnError(f"input {name}: {src} does not exist")
            # harness instruction/config files in inputs (e.g. repo snapshots in benchmark
            # results) would steer the session as instructions: they are left out
            found = find_named(src, config.harness_files) if src.is_dir() else []
            if found:
                excluded[name] = found
            failed = await asyncio.to_thread(_copy_in, src, cwd / name, tuple(config.harness_files))
            if failed:
                raise SpawnError(f"input {name}: could not read {failed[:5]}")
        input_digests = {name: _digest(cwd / name) for name in input_names}
        compaction = _compaction_env(config, role_cfg.context_window, role_cfg.compact_at_tokens, model)
        config_dir, settings_file, settings_env = _write_claude_config(
            work, config, role_cfg.endpoint, key, model, compaction, skills, role_cfg.settings
        )
        env = _process_env(config, work, config_dir, role_cfg.env_passthrough, settings_env)
        invocation = render_template(
            config.cli_templates[role_cfg.cli],
            _variables(config, cwd, settings_file, {"role": role, "model": model, "session_id": ""}), prompt,
        )
        await admin.register(key, meta_dir / "gateway.jsonl", role_cfg.endpoint, "teacher", model)
        try:
            result = await run_process(
                invocation, cwd, role_cfg.timeout_s,
                meta_dir / f"{role}-{attempt}.stdout.json", meta_dir / f"{role}-{attempt}.stderr.log", env,
            )
            drained = await admin.drain(key)
        finally:
            await admin.unregister(key)
        problems = [
            f"output {name} contains symlinks: {links[:5]}"
            for name in [*outputs, *optional_outputs]
            if (links := find_symlinks(cwd / name))
        ]
        problems += [f"output {name} was not written" for name in outputs if not (cwd / name).exists()]
        # a session that timed out or failed is not successful, whatever it left behind (export
        # applies the same rule to judge and validator records)
        if result.timed_out:
            problems.append(f"the session timed out after {role_cfg.timeout_s}s")
        elif result.returncode != 0:
            problems.append(f"the CLI exited with code {result.returncode}")
        if not problems:
            for check in checks:
                problems.extend(check(cwd))
        staged: list[str] = []
        output_digests: dict[str, str] = {}
        if not problems:
            for name in [*outputs, *optional_outputs]:
                if (cwd / name).exists():
                    output_digests[name] = _digest(cwd / name)
                    failed = await asyncio.to_thread(_copy_in, cwd / name, dest / name)
                    problems.extend(f"output {name}: could not copy {f}" for f in failed)
            staged, stage_problems = stage_new_skills(config, cwd, {"role": role, "hint": hint, **(origin or {})})
            if stage_problems:
                log.warning("new skills not staged: %s", stage_problems)
        cli = parse_cli_result(result.stdout_path)
        record = {
            "ok": not problems,
            "problems": problems,
            "role": role,
            "endpoint": role_cfg.endpoint,
            "model": model,
            "attempt": attempt,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "drained": drained,
            "duration_s": result.duration_s,
            "session_id": cli.get("session_id"),
            "stdout": str(result.stdout_path),
            "staged_skills": staged,
            "inputs": input_digests,
            "excluded_from_inputs": excluded,
            "prompt_sha256": text_digest(prompt),
            "outputs": output_digests,
        }
    finally:
        removed = await asyncio.to_thread(remove_tree, work)
    record["scratch_removed"] = removed
    if not removed:
        log.warning("scratch dir %s could not be removed completely", work)
    write_json(meta_dir / f"{role}-{attempt}.spawn.json", record)
    return record


# --- rollout session handles -------------------------------------------------------------


def _task_version(task_dir: Path) -> str | None:
    """The task digest from the unpacked bundle's manifest, after checking that instruction.md
    and workspace/ are still exactly the files it lists (None for an unbundled task dir)."""
    manifest_path = task_dir / TASK_MANIFEST_COPY
    if not manifest_path.exists():
        return None
    manifest = read_json(manifest_path)
    present = {"instruction.md": file_digest(task_dir / "instruction.md")}
    for rel, path, kind in walk_tree(task_dir / "workspace"):
        present[f"workspace/{rel}"] = file_digest(path) if kind == FILE else kind
    if present != manifest.get("files"):
        raise SpawnError(f"{task_dir} no longer matches its bundle manifest (modified after unpack?)")
    return manifest.get("task_sha256")


def _handle_lock(config: Config, out_dir: Path, harness: str, wait_s: float = 0):
    stale = config.require_harness(harness).timeout_s + 600
    return file_lock(out_dir / SESSION_LOCK, wait_s=wait_s, stale_s=stale)


async def open_session(config: Config, harness: str, task_dir: Path, out_dir: Path,
                       admin: GatewayAdmin | None = None) -> dict[str, Any]:
    config.require_harness(harness)
    config.require_environment()
    _check_sandbox(config)
    if not (task_dir / "instruction.md").is_file() or not (task_dir / "workspace").is_dir():
        raise SpawnError(f"{task_dir} needs instruction.md and workspace/")
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        with _handle_lock(config, out_dir, harness):
            if (out_dir / SESSION_FILE).exists():
                raise SpawnError(f"{out_dir} already holds an attempt; use a new rollout id for a retry")
            return await _open_locked(config, harness, task_dir, out_dir, admin or admin_client(config))
    except LockError as exc:
        raise SpawnError(f"{out_dir} is being opened or used by another process") from exc


async def _open_locked(config: Config, harness: str, task_dir: Path, out_dir: Path,
                       admin: GatewayAdmin) -> dict[str, Any]:
    harness_cfg = config.require_harness(harness)
    task_sha256 = _task_version(task_dir)
    sweep_sandbox(config)
    work = scratch_dir(config, "rollout", out_dir.name)
    cwd = work / "workspace"
    await asyncio.to_thread(copy_tree, task_dir / "workspace", cwd)
    # the first turn always sends the task's instruction, from a copy taken now
    instruction = (task_dir / "instruction.md").read_text(encoding="utf-8")
    (work / "instruction.md").write_text(instruction, encoding="utf-8")
    key = f"r-{safe_id(harness, 16)}-{safe_id(out_dir.name, 48)}-{secrets.token_hex(8)}"
    model = config.endpoints[harness_cfg.endpoint].model
    compaction = _compaction_env(config, harness_cfg.context_window, harness_cfg.compact_at_tokens, model)
    config_dir, settings_file, _ = _write_claude_config(work, config, harness_cfg.endpoint, key, model, compaction, {},
                                                        harness_cfg.settings)
    await admin.register(key, out_dir / "gateway.jsonl", harness_cfg.endpoint, "rollout", model)
    state = {
        "harness": harness,
        "endpoint": harness_cfg.endpoint,
        "model": model,
        "key": key,
        "task_dir": str(task_dir.resolve()),
        "task_sha256": task_sha256,
        "instruction_sha256": text_digest(instruction),
        "scratch": str(work),
        "cwd": str(cwd),
        "config_dir": str(config_dir),
        "settings_file": str(settings_file),
        "opened_at": time.time(),
        # the student's budget counts only time spent inside its own turns, so time the
        # operator or the simulated user takes between turns is never blamed on the student
        "budget_s": harness_cfg.timeout_s,
        "used_s": 0.0,
        "session_id": None,
        "turns": [],
        "closed": None,
    }
    write_json(out_dir / SESSION_FILE, state)
    return state


def _load_open(out_dir: Path) -> dict[str, Any]:
    path = out_dir / SESSION_FILE
    if not path.exists():
        raise SpawnError(f"{out_dir} has no session; run `trajevo spawn open` first")
    state = read_json(path)
    if state.get("closed") is not None:
        raise SpawnError(f"session in {out_dir} is already closed")
    return state


async def run_turn(config: Config, out_dir: Path, prompt: str | None = None) -> dict[str, Any]:
    """One turn: the first sends the task's instruction, later turns ``--resume`` with the
    user's message (``prompt``)."""
    state = _load_open(out_dir)
    try:
        with _handle_lock(config, out_dir, state["harness"]):
            return await _run_turn_locked(config, out_dir, prompt)
    except LockError as exc:
        raise SpawnError(f"session in {out_dir} is busy (another turn or close is running)") from exc


async def _run_turn_locked(config: Config, out_dir: Path, prompt: str | None) -> dict[str, Any]:
    state = _load_open(out_dir)
    harness_cfg = config.require_harness(state["harness"])
    n = len(state["turns"]) + 1
    work = Path(state["scratch"])
    if n == 1:
        if prompt is not None:
            raise SpawnError("the first turn always sends the task's instruction.md; --prompt-file is for later turns")
        prompt = (work / "instruction.md").read_text(encoding="utf-8")
    elif prompt is None or not prompt.strip():
        raise SpawnError("turns after the first need a non-empty prompt (the user's message)")
    remaining = state["budget_s"] - state["used_s"]
    if remaining > 0 and n > 1 and not state["session_id"]:
        raise SpawnError("the first turn produced no session id; cannot --resume (close this attempt)")
    if remaining <= 0:
        turn = {"n": n, "returncode": None, "timed_out": True, "duration_s": 0.0, "skipped": "turn budget used up"}
    else:
        cli = harness_cfg.cli if n == 1 else harness_cfg.resume_cli
        env = _process_env(config, work, Path(state["config_dir"]), harness_cfg.env_passthrough,
                           read_json(Path(state["settings_file"]))["env"])
        variables = _variables(config, Path(state["cwd"]), Path(state["settings_file"]),
                               {"session_id": state["session_id"] or "", "harness": state["harness"],
                                "model": state["model"]})
        invocation = render_template(config.cli_templates[cli], variables, prompt)
        os.utime(work)  # activity: the sweep only removes scratch dirs untouched for sandbox_max_age_h
        result: ProcessResult = await run_process(
            invocation, Path(state["cwd"]), remaining,
            out_dir / "cli" / f"turn_{n}.stdout.json", out_dir / "cli" / f"turn_{n}.stderr.log", env,
        )
        os.utime(work)
        cli_result = parse_cli_result(result.stdout_path)
        if cli_result.get("session_id"):
            state["session_id"] = cli_result["session_id"]  # always resume the latest state
        state["used_s"] += result.duration_s
        turn = {
            "n": n,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "duration_s": result.duration_s,
            "session_id": cli_result.get("session_id"),
            "is_error": bool(cli_result.get("is_error")),
            "result": cli_result.get("result"),
        }
    turn["prompt_sha256"] = text_digest(prompt)  # export ties every user turn to its source
    state["turns"].append(turn)
    write_json(out_dir / SESSION_FILE, state)
    return turn


async def close_session(config: Config, out_dir: Path, admin: GatewayAdmin | None = None) -> dict[str, Any]:
    path = out_dir / SESSION_FILE
    if not path.exists():
        raise SpawnError(f"{out_dir} has no session")
    state = read_json(path)
    if state.get("closed") is not None:
        return state
    try:
        with _handle_lock(config, out_dir, state["harness"], wait_s=30):
            state = read_json(path)
            if state.get("closed") is not None:
                return state
            admin = admin or admin_client(config)
            closing = state.get("closing")
            if closing is None:  # first attempt; a retried close keeps what the first one saw
                status = await admin.status(state["key"])
                try:
                    drained = await admin.drain(state["key"])
                finally:
                    await admin.unregister(state["key"])
                closing = {"registered": status["registered"], "drained": drained}
                state["closing"] = closing
                write_json(path, state)
            cwd = Path(state["cwd"])
            uncopied = await asyncio.to_thread(copy_tree, cwd, out_dir / "workspace") if cwd.exists() else ["<workspace>"]
            removed = await asyncio.to_thread(remove_tree, Path(state["scratch"]))
            if not removed:
                log.warning("scratch dir %s could not be removed completely", state["scratch"])
            state["closed"] = {"at": time.time(), "drained": closing["drained"],
                               "registration_lost": not closing["registered"], "uncopied": uncopied,
                               "scratch_removed": removed}
            write_json(path, state)
            return state
    except LockError as exc:
        raise SpawnError(f"session in {out_dir} is busy (a turn is still running)") from exc


async def run_rollout(config: Config, harness: str, task_dir: Path, out_dir: Path,
                      admin: GatewayAdmin | None = None) -> dict[str, Any]:
    """Single-turn convenience: open + first turn + close."""
    admin = admin or admin_client(config)
    await open_session(config, harness, task_dir, out_dir, admin)
    try:
        await run_turn(config, out_dir)
    finally:
        state = await close_session(config, out_dir, admin)
    return state
