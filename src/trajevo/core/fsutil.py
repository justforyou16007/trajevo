"""Small file helpers shared by every tool: JSON(L), link-aware walking, safe names."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

FILE, LINK, SPECIAL, DIRECTORY = "file", "link", "special", "directory"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _replace_file(source: str | Path, destination: Path) -> None:
    # Windows readers and virus scanners can briefly deny delete sharing.
    # Retain the atomic replacement instead of exposing partially written JSON.
    for attempt in range(10):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 9:
                raise
            time.sleep(min(0.02 * (attempt + 1), 0.1))


def write_json(path: Path, data: Any) -> None:
    """Atomic: a crash never leaves a half-written record."""
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def write_text(path: Path, text: str) -> None:
    """Atomic UTF-8 write; replacing a link replaces the link itself, never its target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        _replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_inside(root: Path, relative: str, text: str) -> Path:
    """Write into a directory another party controls (an agent workspace) without following
    any link it planted; raises ValueError when the destination leaves ``root``."""
    path = root / relative
    folders = [root / Path(relative).parents[i] for i in range(len(Path(relative).parents) - 1)]
    def contained() -> bool:
        return not any(is_link(folder) for folder in folders) and (
            not path.parent.exists() or path.parent.resolve().is_relative_to(root.resolve()))
    if not contained():
        raise ValueError(f"{relative} must stay inside {root.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not contained():
        raise ValueError(f"{relative} must stay inside {root.name}")
    if is_link(path) or not path.is_file() or path.read_bytes() != text.encode("utf-8"):
        write_text(path, text)
    return path


def read_jsonl(path: Path) -> list[dict]:
    """The JSON objects of an append-only log, skipping a line torn by an interrupted append."""
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def last_jsonl(path: Path, accept: Callable[[dict], bool] = lambda row: True) -> dict | None:
    """The last object of an append-only log that ``accept``s, read from the end: model call
    records hold whole conversations and grow to many megabytes."""
    if not path.is_file():
        return None
    with path.open("rb") as fh:
        end = fh.seek(0, 2)
        partial = b""
        while end > 0:
            start = max(0, end - 65536)
            fh.seek(start)
            lines = (fh.read(end - start) + partial).split(b"\n")
            end = start
            # The first piece may continue further back; it is parsed once its start is read.
            partial, complete = (b"", lines) if end == 0 else (lines[0], lines[1:])
            for line in reversed(complete):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and accept(row):
                    return row
    return None


def append_jsonl(path: Path, rows: Iterable[Any]) -> None:
    """Append rows to a log, first closing a line an interrupted append left open so they stay parseable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        fh.seek(0, 2)
        if fh.tell():
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                fh.write(b"\n")
        fh.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8"))


def write_jsonl(path: Path, rows: Iterable[Any]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    count = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                count += 1
        _replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return count


def file_digest(path: Path) -> str:
    if not path.is_file():
        return ""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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


def walk_tree(root: Path, *, include_dirs: bool = False) -> list[tuple[str, Path, str]]:
    """Sorted ``(relative posix path, path, kind)`` under ``root`` without following links;
    kind is ``file``, ``link`` (not descended) or ``special``. Directories are not listed."""
    out: list[tuple[str, Path, str]] = []
    if not root.is_dir() or is_link(root):
        return out
    for current, dirs, names in os.walk(root, followlinks=False):
        base = Path(current)
        for name in list(dirs):
            if is_link(base / name):
                dirs.remove(name)
                out.append(((base / name).relative_to(root).as_posix(), base / name, LINK))
            elif include_dirs:
                out.append(((base / name).relative_to(root).as_posix(), base / name, DIRECTORY))
        for name in names:
            path = base / name
            kind = LINK if is_link(path) else FILE if path.is_file() else SPECIAL
            out.append((path.relative_to(root).as_posix(), path, kind))
    return sorted(out)


def _make_writable(func: Any, path: str, _exc: Any) -> None:
    for target in (os.path.dirname(path), path):
        try:
            os.chmod(target, stat.S_IRWXU)
        except OSError:
            pass
    func(path)


def remove_tree(path: Path) -> bool:
    """Delete a tree, also read-only parts (git objects on Windows). True if it is gone."""
    if not path.exists() and not path.is_symlink():
        return True
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=_make_writable)
        else:  # pragma: no cover - Python < 3.12
            shutil.rmtree(path, onerror=_make_writable)
    except OSError:
        pass
    return not path.exists()


def copy_tree(src: Path, dst: Path, exclude: Iterable[str] = ()) -> None:
    """Replace ``dst`` with a copy of ``src``; links, special files and ``exclude``d names
    (case-insensitive) are left out."""
    skip = {n.casefold() for n in exclude}

    def ignore(directory: str, names: list[str]) -> set[str]:
        out = set()
        for name in names:
            path = Path(directory) / name
            if name.casefold() in skip or is_link(path) or not (path.is_dir() or path.is_file()):
                out.add(name)
        return out

    if dst.exists() and not remove_tree(dst):
        raise OSError(f"cannot remove {dst}")
    shutil.copytree(src, dst, ignore=ignore)


def copy_in(src: Path, dst: Path, exclude: Iterable[str] = ()) -> None:
    if src.is_dir():
        copy_tree(src, dst, exclude)
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)


_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def safe_part(part: str) -> bool:
    """A path segment that means the same thing on POSIX and Windows."""
    if part in ("", ".", "..") or part != part.strip() or part.endswith("."):
        return False
    if any(ch in part for ch in ':\\<>"|?*') or any(ord(ch) < 32 for ch in part):
        return False
    return part.split(".")[0].lower() not in _RESERVED


def safe_relative(name: str) -> str:
    """A relative path that stays inside its parent on POSIX and Windows, or ValueError."""
    parts = name.replace("\\", "/").split("/")
    if not name or name.startswith(("/", "\\")) or not all(safe_part(p) for p in parts):
        raise ValueError(f"{name!r} must be a plain relative path")
    return "/".join(parts)
