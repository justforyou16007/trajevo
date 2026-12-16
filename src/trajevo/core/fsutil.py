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
    """Read a JSON file, retrying transient Windows sharing violations while another process
    replaces it atomically."""
    for attempt in range(30):
        try:
            return json.loads(path.read_text(encoding="utf-8-sig"))
        except PermissionError:
            if os.name != "nt" or attempt == 29:
                raise
            time.sleep(min(0.02 * (attempt + 1), 0.12))


def _replace_file(source: str | Path, destination: Path) -> None:
    # Windows readers and virus scanners can briefly deny delete sharing (larger exports can be held
    # open for a second or two by dashboard reads or AV scanning). Retry up to ~3s atomically.
    for attempt in range(30):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 29:
                raise
            time.sleep(min(0.02 * (attempt + 1), 0.12))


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
    """The JSON objects of an append-only log (gzipped when it ends in .gz, as an archived run keeps
    it), skipping a line torn by an interrupted append."""
    if not path.is_file():
        return []
    rows = []
    if path.suffix == ".gz":
        import gzip
        stream = gzip.open(path, "rt", encoding="utf-8-sig", errors="replace")
    else:
        stream = path.open("r", encoding="utf-8-sig", errors="replace")
    with stream:
        for line in stream:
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


def write_jsonl(path: Path, rows: Iterable[Any], digest: dict | None = None) -> int:
    """Atomic; with `digest`, fills in the size and SHA-256 of what was written, hashed as it was
    written rather than read back."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    count, hashed, size = 0, hashlib.sha256(), 0
    try:
        with os.fdopen(fd, "wb") as fh:
            for row in rows:
                line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
                fh.write(line)
                if digest is not None:
                    hashed.update(line)
                    size += len(line)
                count += 1
        _replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    if digest is not None:
        digest.update(bytes=size, sha256=hashed.hexdigest())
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
