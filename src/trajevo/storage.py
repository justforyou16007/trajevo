"""File helpers and the directory conventions shared by every tool and stage prompt.

There is no pipeline state here: a stage is done when its products exist (agents check
the directories). Only paths are fixed, so tools and prompts agree on where things live.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Files of a task that define it. The leakage record and the export gate hash exactly these.
TASK_FILES = ("instruction.md", "rubric.json", "user_sim.md")
TASK_WORKSPACE = "workspace"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    """Atomic write so a crash never leaves a half-written record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def iter_jsonl(path: Path) -> Iterator[Any]:
    if not path.exists():
        return
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def write_jsonl(path: Path, rows: Iterable[Any]) -> int:
    """Atomic, with a private temp file (concurrent writers never share one)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return count


def write_text_exact(path: Path, text: str) -> None:
    """Atomic UTF-8 write of exactly ``text`` (no newline translation): files whose digest is
    evidence must have the same bytes on every OS."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def append_jsonl(path: Path, row: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def is_link(path: Path) -> bool:
    """Symlinks and, on Windows, junctions and other reparse points: never followed."""
    if path.is_symlink():
        return True
    if sys.platform == "win32":
        try:
            return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except OSError:
            return False
    return False


FILE, LINK, SPECIAL = "file", "link", "special"


def walk_tree(root: Path) -> list[tuple[str, Path, str]]:
    """Sorted ``(relative posix path, path, kind)`` under ``root`` without following links.

    ``kind`` is ``file``, ``link`` (symlink / junction, never descended) or ``special`` (fifo,
    socket, device). Directories themselves are not listed.
    """
    out: list[tuple[str, Path, str]] = []
    if not root.is_dir() or is_link(root):
        return out
    for current, dirs, names in os.walk(root, followlinks=False):
        base = Path(current)
        for name in list(dirs):
            if is_link(base / name):
                dirs.remove(name)
                out.append(((base / name).relative_to(root).as_posix(), base / name, LINK))
        for name in names:
            path = base / name
            kind = LINK if is_link(path) else FILE if path.is_file() else SPECIAL
            out.append((path.relative_to(root).as_posix(), path, kind))
    return sorted(out)


def _uncopyable(exclude: frozenset[str]):
    """copytree ignore callback: junctions, special files and ``exclude``d names (case-
    insensitive) are skipped; symlinks stay links."""

    def ignore(directory: str, names: list[str]) -> set[str]:
        skipped = set()
        for name in names:
            path = Path(directory) / name
            if name.casefold() in exclude:
                skipped.add(name)
            elif path.is_symlink():
                continue
            elif is_link(path) or not (path.is_dir() or path.is_file()):
                skipped.add(name)
        return skipped

    return ignore


def _make_writable(func: Any, path: str, _exc: Any) -> None:
    """Read-only files (git objects on Windows) and write-protected directories (POSIX)."""
    for target in (os.path.dirname(path), path):
        try:
            os.chmod(target, stat.S_IRWXU)
        except OSError:
            pass
    func(path)


def _unlock_tree(root: Path) -> None:
    """Give the owner full access to every directory (before descending into it) and file."""
    try:
        os.chmod(root, stat.S_IRWXU)
    except OSError:
        pass
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not is_link(Path(current, d))]  # never through a junction
        for name in [*dirs, *files]:
            path = Path(current, name)
            if not is_link(path):
                try:
                    os.chmod(path, stat.S_IRWXU)
                except OSError:
                    pass


def remove_tree(path: Path) -> bool:
    """Delete a directory tree, also when the agent made parts of it read-only or unreadable.
    True if it is gone afterwards."""
    if not path.exists() and not path.is_symlink():
        return True
    for attempt in range(2):
        if attempt:
            _unlock_tree(path)
        try:
            if sys.version_info >= (3, 12):
                shutil.rmtree(path, onexc=_make_writable)
            else:  # pragma: no cover - Python < 3.12
                shutil.rmtree(path, onerror=_make_writable)
        except OSError:
            pass
        if not path.exists():
            return True
    return False


def copy_tree(src: Path, dst: Path, exclude: Iterable[str] = ()) -> list[str]:
    """Replace ``dst`` with a copy of ``src``; return the entries that could not be copied.

    Symlinks are copied as links, never followed; junctions, special files (fifos, sockets)
    and entries named in ``exclude`` are skipped. Unreadable files are listed instead of
    aborting the copy."""
    if dst.exists() and not remove_tree(dst):
        raise OSError(f"cannot remove {dst}")
    if not src.exists():
        dst.mkdir(parents=True)
        return []
    try:
        shutil.copytree(src, dst, symlinks=True, ignore=_uncopyable(frozenset(n.casefold() for n in exclude)))
    except shutil.Error as exc:  # raised at the end, after everything else was copied
        failed = {Path(entry[0]) for entry in exc.args[0]}
        return sorted(p.relative_to(src).as_posix() if p.is_relative_to(src) else str(p) for p in failed)
    return []


def file_digest(path: Path) -> str:
    if not path.exists():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_text(text: str) -> str:
    """A message as a person reads it: BOM, line endings and surrounding whitespace do not
    count (they are lost or added whenever text is passed through files)."""
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()


def text_digest(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def tree_digest(root: Path) -> str:
    """Fingerprint of relative paths and contents (links by their target)."""
    if not root.exists():
        return ""
    digest = hashlib.sha256()
    for rel, path, kind in walk_tree(root):
        if kind == LINK:
            target = os.readlink(path) if path.is_symlink() else "<reparse point>"
            digest.update(f"L:{rel}:{target}\n".encode())
        elif kind == FILE:
            digest.update(f"F:{rel}:{file_digest(path)}\n".encode())
    return digest.hexdigest()


def task_digest(task_dir: Path) -> str:
    """Identity of a task's content: any change to it invalidates its leakage record."""
    digest = hashlib.sha256()
    for name in TASK_FILES:
        digest.update(f"{name}:{file_digest(task_dir / name)}\n".encode())
    digest.update(f"{TASK_WORKSPACE}:{tree_digest(task_dir / TASK_WORKSPACE)}\n".encode())
    return digest.hexdigest()


def find_symlinks(path: Path) -> list[str]:
    """Links (symlinks, junctions) at or below ``path``."""
    if is_link(path):
        return [path.name]
    return [rel for rel, _, kind in walk_tree(path) if kind == LINK]


def find_named(root: Path, names: Iterable[str]) -> list[str]:
    """Paths under ``root`` that are, or sit inside, an entry with one of ``names``
    (case-insensitive), reported up to that entry."""
    wanted = {n.casefold() for n in names}
    found = set()
    for rel, _, _ in walk_tree(root):
        parts = rel.split("/")
        for i, part in enumerate(parts):
            if part.casefold() in wanted:
                found.add("/".join(parts[: i + 1]))
                break
    return sorted(found)


@dataclass(frozen=True)
class RunLayout:
    """Directory conventions of one iteration under ``run_root/iter_NNN`` (local side only)."""

    run_root: Path
    iteration: int

    @property
    def iter_dir(self) -> Path:
        return self.run_root / f"iter_{self.iteration:03d}"

    @property
    def directions(self) -> Path:
        return self.iter_dir / "feedback" / "directions.json"

    @property
    def tasks_dir(self) -> Path:
        return self.iter_dir / "tasks"

    @property
    def selection(self) -> Path:
        return self.iter_dir / "curate" / "selection.json"

    @property
    def difficulty(self) -> Path:
        return self.iter_dir / "curate" / "difficulty.json"

    @property
    def export_dir(self) -> Path:
        return self.iter_dir / "export"

    def task_dir(self, task_id: str) -> Path:
        return self.tasks_dir / task_id

    def rollout_dir(self, task_id: str, rollout_id: str) -> Path:
        return self.task_dir(task_id) / "rollouts" / rollout_id

    def describe(self) -> dict[str, Any]:
        """Machine-readable conventions for agents (`trajevo layout`)."""
        return {
            "iter_dir": str(self.iter_dir),
            "directions": str(self.directions),
            "tasks_dir": str(self.tasks_dir),
            "task": {
                "dir": str(self.tasks_dir / "<task_id>"),
                "files": ["direction.json", "rubric.json", "instruction.md", "workspace/",
                          "user_sim.md (conversation tasks only)", "leakage.json (written by trajevo leakage)"],
            },
            "rollout": {
                "dir": str(self.tasks_dir / "<task_id>" / "rollouts" / "<rollout_id>"),
                "files": ["gateway.jsonl", "sim.jsonl", "dialogue.jsonl", "session.json", "workspace/", "cli/",
                          "trace.json", "transcript.md", "grades/<judge>/grade.json", "outcome.json"],
            },
            "selection": str(self.selection),
            "difficulty": str(self.difficulty),
            "export_dir": str(self.export_dir),
        }


class LockError(RuntimeError):
    pass


@contextmanager
def file_lock(path: Path, wait_s: float = 30, stale_s: float | None = None) -> Iterator[None]:
    """Exclusive lock via an O_EXCL lock file (works across processes on POSIX and Windows)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time()}".encode())
            os.close(fd)
            break
        except FileExistsError:
            if stale_s is not None:
                try:
                    if time.time() - path.stat().st_mtime > stale_s:
                        path.unlink(missing_ok=True)
                        continue
                except FileNotFoundError:
                    continue
            if time.monotonic() >= deadline:
                raise LockError(f"{path} is held by another process") from None
            time.sleep(0.1)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def safe_relative(name: str) -> str:
    """A relative path that stays inside its parent on POSIX and Windows, or ValueError."""
    rel = name.replace("\\", "/")
    parts = [p for p in rel.split("/")]
    bad = (not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts)
           or any(":" in p or p != p.strip() for p in parts))
    if bad:
        raise ValueError(f"{name!r} must be a plain relative path (no '..', '.', drive or absolute part)")
    return "/".join(parts)
