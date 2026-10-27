"""``trajevo bundle``: the only way files cross between the local and the generation side.

Outbound (``task``): instruction.md + workspace/ — nothing else. Packing requires a current,
passing leakage record (which also covers rubric / user_sim content in the workspace) and a
workspace without harness instruction/config files. Unpacking leaves the manifest as ``.bundle.json``
next to the files: for a task, ``spawn open`` checks the files against it and records the
task version; for a result, ``trace`` reads what was skipped.

Inbound (``result``): the rollout's gateway log, session record, final workspace and CLI
output. Whatever the student left in the workspace that cannot cross safely is skipped and
listed in the manifest: links (symlinks, junctions), special files, names that are not
portable between POSIX and Windows (or collide when case is ignored), and harness
instruction/config files (they would reach the judge as instructions). After packing, the
generation-side rollout directory is deleted, so later sessions cannot read earlier answers;
the bundle itself must then be moved off the generation side.

Unpacking validates the manifest and every member name (no links, traversal, drive letters,
reserved device names, case collisions or files outside the whitelist), streams and checks
every digest before writing anything, keeps the executable bit, and never overwrites files.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import IO, Any

from trajevo.config import DEFAULT_HARNESS_FILES, Config
from trajevo.leakage import current_digest, record_problem
from trajevo.storage import FILE, LINK, file_digest, find_named, read_json, remove_tree, task_digest, walk_tree

MANIFEST = "bundle.json"
TASK_MANIFEST_COPY = ".bundle.json"
TASK, RESULT = "task", "result"
_TASK_FILES = {"instruction.md"}
_TASK_DIRS = {"workspace"}
_RESULT_FILES = {"gateway.jsonl", "session.json"}
_RESULT_DIRS = {"workspace", "cli"}
_RESULT_EXTRA = {".session.lock"}  # may sit in a generation-side rollout dir, never shipped
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}
_CHUNK = 1 << 20


class BundleError(RuntimeError):
    pass


def _allowed(kind: str, rel: PurePosixPath) -> bool:
    top = rel.parts[0]
    if kind == TASK:
        return (len(rel.parts) == 1 and top in _TASK_FILES) or (top in _TASK_DIRS and len(rel.parts) > 1)
    return (len(rel.parts) == 1 and top in _RESULT_FILES) or (top in _RESULT_DIRS and len(rel.parts) > 1)


def _safe_part(part: str) -> bool:
    """A member path segment that means the same thing on POSIX and Windows."""
    if part in ("", ".", "..") or part != part.strip() or part.endswith("."):
        return False
    if any(ch in part for ch in ':\\<>"|?*') or any(ord(ch) < 32 for ch in part):
        return False
    return part.split(".")[0].lower() not in _RESERVED


def _members(root: Path, kind: str, harness_files: Iterable[str]) -> tuple[list[tuple[str, Path]], dict[str, list[str]]]:
    """(files to ship, skipped paths by reason) among the whitelisted entries of ``root``."""
    skipped: dict[str, set[str]] = {"links": set(), "special_files": set(), "non_portable_names": set(),
                                    "harness_files": set()}
    harness = [f"workspace/{rel}" for rel in find_named(root / "workspace", harness_files)]
    candidates: list[tuple[str, Path]] = []
    for rel, path, entry_kind in walk_tree(root):
        if not _allowed(kind, PurePosixPath(rel)):
            continue
        if entry_kind == LINK:
            skipped["links"].add(rel)
        elif entry_kind != FILE:
            skipped["special_files"].add(rel)
        elif any(rel == h or rel.startswith(h + "/") for h in harness):
            skipped["harness_files"].add(rel)
        elif not all(_safe_part(p) for p in PurePosixPath(rel).parts):
            skipped["non_portable_names"].add(rel)
        else:
            candidates.append((rel, path))
    folded: dict[str, list[str]] = {}
    for rel, _ in candidates:
        folded.setdefault(rel.casefold(), []).append(rel)
    clashes = {rel for names in folded.values() if len(names) > 1 for rel in names}
    skipped["non_portable_names"] |= clashes  # would overwrite each other on Windows / macOS
    chosen = [(rel, path) for rel, path in candidates if rel not in clashes]
    return chosen, {k: sorted(v) for k, v in skipped.items()}


def _write_tar(out_file: Path, members: list[tuple[str, Path]], manifest: dict[str, Any]) -> None:
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_file, "w:gz") as tar:
        data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        info = tarfile.TarInfo(MANIFEST)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
        for name, path in members:
            tar.add(path, arcname=name, recursive=False)


def _digests(members: list[tuple[str, Path]]) -> dict[str, str]:
    return {name: file_digest(path) for name, path in members}


def pack_task(task_dir: Path, out_file: Path, config: Config) -> dict[str, Any]:
    problem = record_problem(task_dir, current_digest(config))
    if problem:
        raise BundleError(f"{task_dir.name}: {problem}")
    if not (task_dir / "instruction.md").is_file() or not (task_dir / "workspace").is_dir():
        raise BundleError(f"{task_dir.name}: needs instruction.md and workspace/")
    members, skipped = _members(task_dir, TASK, config.harness_files)
    problems = {k: v[:5] for k, v in skipped.items() if v}
    if problems:
        raise BundleError(f"{task_dir.name}: the workspace has entries that cannot be shipped: {problems}")
    manifest = {"kind": TASK, "task_id": task_dir.name, "task_sha256": task_digest(task_dir), "files": _digests(members)}
    _write_tar(out_file, members, manifest)
    return manifest


def pack_result(rollout_dir: Path, out_file: Path, keep: bool = False,
                harness_files: Iterable[str] = DEFAULT_HARNESS_FILES) -> dict[str, Any]:
    session = rollout_dir / "session.json"
    if not session.exists() or read_json(session).get("closed") is None:
        raise BundleError(f"{rollout_dir}: the session is not closed (run `trajevo spawn close`)")
    foreign = sorted(p.name for p in rollout_dir.iterdir() if p.name not in _RESULT_FILES | _RESULT_DIRS | _RESULT_EXTRA)
    if foreign:
        # a local rollout dir (dialogue, grades …) must never be packed and deleted by mistake
        raise BundleError(f"{rollout_dir} is not a generation-side rollout dir (it also holds {foreign[:5]})")
    members, skipped = _members(rollout_dir, RESULT, harness_files)
    manifest = {"kind": RESULT, "rollout": rollout_dir.name, "skipped": skipped, "files": _digests(members)}
    _write_tar(out_file, members, manifest)
    if not keep and not remove_tree(rollout_dir):
        raise BundleError(f"bundle written, but {rollout_dir} could not be deleted completely; remove it by hand")
    return manifest


def _check_member(member: tarfile.TarInfo, kind: str) -> PurePosixPath:
    rel = PurePosixPath(member.name)
    if not member.isfile() or rel.is_absolute() or "\\" in member.name or not rel.parts:
        raise BundleError(f"rejected member {member.name!r}")
    if not all(_safe_part(part) for part in rel.parts):
        raise BundleError(f"rejected member {member.name!r}")
    if not _allowed(kind, rel):
        raise BundleError(f"{member.name!r} is not allowed in a {kind} bundle")
    return rel


def _open(bundle: Path) -> tarfile.TarFile:
    try:
        return tarfile.open(bundle, "r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise BundleError(f"cannot read bundle {bundle}: {exc}") from exc


def _copy(source: IO[bytes], out: IO[bytes] | None = None) -> str:
    """Stream ``source`` (into ``out`` if given) and return its sha256."""
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(_CHUNK), b""):
        digest.update(chunk)
        if out is not None:
            out.write(chunk)
    return digest.hexdigest()


def _validate(bundle: Path, dest: Path, kind: str) -> tuple[dict[str, Any], dict[str, Path]]:
    """First pass: manifest, names, digests and targets. Nothing is written."""
    root = dest.resolve()
    targets: dict[str, Path] = {}
    folded: set[str] = set()
    manifest: dict[str, Any] | None = None
    expected: dict[str, str] = {}
    with _open(bundle) as tar:
        for member in tar:
            if member.name == MANIFEST:
                if manifest is not None or not member.isfile():
                    raise BundleError("bundle has a bad manifest")
                manifest = json.loads(tar.extractfile(member).read().decode("utf-8"))  # type: ignore[union-attr]
                if manifest.get("kind") != kind:
                    raise BundleError(f"expected a {kind!r} bundle, got {manifest.get('kind')!r}")
                expected = dict(manifest.get("files") or {})
                continue
            if manifest is None:
                raise BundleError("bundle manifest must come first")
            rel = _check_member(member, kind)
            if member.name.casefold() in folded:
                raise BundleError(f"{member.name!r} appears twice (names may not differ only in case)")
            folded.add(member.name.casefold())
            if _copy(tar.extractfile(member)) != expected.pop(member.name, None):  # type: ignore[arg-type]
                raise BundleError(f"{member.name!r} does not match the manifest")
            target = dest.joinpath(*rel.parts)
            if root not in target.resolve().parents:
                raise BundleError(f"{member.name!r} would land outside {dest}")
            if target.exists():
                raise BundleError(f"{dest} already has {member.name}")
            targets[member.name] = target
    if manifest is None:
        raise BundleError("bundle has no manifest")
    if expected:
        raise BundleError(f"bundle is missing {sorted(expected)[:5]}")
    return manifest, targets


def unpack(bundle: Path, dest: Path, kind: str) -> dict[str, Any]:
    """Extract a bundle of ``kind`` into ``dest`` after validating every member.

    Existing files are never overwritten (a local rollout dir already holds the local-only
    sim log and dialogue when the result comes back).
    """
    manifest, targets = _validate(bundle, dest, kind)
    with _open(bundle) as tar:
        for member in tar:
            target = targets.get(member.name)
            if target is None:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                digest = _copy(tar.extractfile(member), out)  # type: ignore[arg-type]
            if digest != manifest["files"][member.name]:
                raise BundleError(f"{member.name!r} changed while unpacking")
            if sys.platform != "win32" and member.mode & 0o111:
                os.chmod(target, 0o755)
    if kind == TASK:
        (dest / "workspace").mkdir(parents=True, exist_ok=True)  # an empty workspace has no files
    # kept next to the files: the task version for spawn, what was skipped for trace
    with (dest / TASK_MANIFEST_COPY).open("x", encoding="utf-8") as fh:
        fh.write(json.dumps(manifest, ensure_ascii=False))
    return manifest
