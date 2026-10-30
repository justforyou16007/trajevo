"""Leakage scripts: keep generated tasks and collected material away from the benchmark, and
keep the rubric out of everything the executing agent (or the simulated user) sees.

Checks (code only; benchmark texts never enter an agent's input):
- benchmark containment: the share of a benchmark text's shingles found in the task text
  (instruction, user_sim.md, rubric, Dockerfile, workspace, skills, MCP definitions). Padding cannot dilute it.
- identical files: a benchmark text reused as a file (line endings normalised).
- judging material: instruction.md, the Dockerfile, workspace, skills and user_sim.md must not carry most
  of the rubric's criteria as whole token runs; the agent's files must not carry most of
  user_sim.md (the simulated user's script is for the simulator only).

Tokens are latin/digit words and single CJK characters. Office documents are read via all
their XML parts, git repositories via git (every object), text as UTF-8 or GB18030; other
files cannot be read and make the check fail unless ``leakage.allow_unchecked_binaries``.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.config import LeakageConfig
from trajevo.fsutil import FILE, file_digest, walk_tree

_CJK = "぀-ヿ㐀-䶿一-鿿豈-﫿가-힯"
_TOKEN = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
_TAG = re.compile(r"<[^>]+>")
_BREAK_TAG = re.compile(r"</?(?:w:p|w:br|w:tab|w:tc|a:p|a:br|text:p|text:h|text:line-break|text:tab|si|c|row)\b[^>]*>")
_KNOWN_BINARIES = {".zip", ".gz", ".tar", ".7z", ".rar", ".doc", ".xls", ".ppt", ".exe", ".dll", ".so"}
# binary data that carries no benchmark wording (arrays, tables, media, meshes): allowed without
# a text comparison, like images
OPAQUE_DATA = {".npz", ".npy", ".parquet", ".feather", ".arrow", ".h5", ".hdf5", ".nc", ".fits", ".mat",
               ".mp4", ".mov", ".avi", ".mkv", ".webm", ".mp3", ".wav", ".flac", ".ogg", ".m4a",
               ".stl", ".ply", ".glb", ".fbx", ".3ds"}
# Office documents are zip archives of XML parts; every part is read (body, comments, notes,
# charts, document properties …), so nothing in the document escapes the check.
_OFFICE = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
_VCS_DIR = ".git"
_IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tif", ".tiff"}
MAX_TASK_TEXT_BYTES = 64 * 1024 * 1024


def tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def shingles(text: str, n: int) -> frozenset[tuple[str, ...]]:
    words = tokens(text)
    if not words:
        return frozenset()
    if len(words) < n:
        return frozenset({tuple(words)})
    return frozenset(tuple(words[i : i + n]) for i in range(len(words) - n + 1))


def containment(part: frozenset, whole: frozenset) -> float:
    """Fraction of ``part`` found in ``whole``."""
    if not part:
        return 0.0
    return len(part & whole) / len(part)


def _is_text(data: bytes) -> bool:
    return b"\0" not in data


def _decode(data: bytes) -> str | None:
    """Text of a file, or None for binaries: any NUL byte, or not UTF-8 / GB18030 and not
    plain Latin-1 text either (more than 1% control characters)."""
    if not _is_text(data):
        return None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    text = data.decode("latin-1")
    controls = sum(1 for ch in text if (ord(ch) < 32 and ch not in "\t\n\r\f") or 0x7F <= ord(ch) < 0xA0)

    return text if controls <= len(text) / 100 else None


def _office_text(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as archive:
            parts = sorted(name for name in archive.namelist() if name.lower().endswith((".xml", ".rels")))
            xml = " ".join(archive.read(name).decode("utf-8", errors="replace") for name in parts)
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    # paragraph / cell / break tags separate words; run tags inside a word (Word splits words
    # into runs freely) must not
    return html.unescape(_TAG.sub("", _BREAK_TAG.sub(" ", xml)))


def _pdf_text(path: Path) -> str | None:
    """Text of a PDF with the optional ``pypdf`` package; None without it or for scans."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001 - a broken PDF is simply unreadable
        return None
    return text if text.strip() else None


def file_text(path: Path, max_bytes: int) -> tuple[str | None, bool]:
    """(text, checkable). Images and opaque binary data are skipped as checkable; PDFs are read
    with pypdf when it is installed; other unreadable files are not checkable."""
    suffix = path.suffix.lower()
    if suffix in _IMAGES or suffix in OPAQUE_DATA:
        return None, True
    if suffix == ".pdf":
        text = _pdf_text(path) if path.stat().st_size <= max_bytes else None
        return text, text is not None
    if suffix in _OFFICE:
        text = _office_text(path)
        return text, text is not None
    if suffix in _KNOWN_BINARIES or path.stat().st_size > max_bytes:
        return None, False
    text = _decode(path.read_bytes())
    return text, text is not None


def git_text(git_dir: Path) -> str | None:
    """Every object of a git repository (all commits, trees and file versions, also ones no
    longer checked out), or None if git cannot read it. Nothing the agent could reach with
    `git log -p` / `git show` escapes the check."""
    git = shutil.which("git")
    if git is None:
        return None
    argv = [git, "-c", "core.fsmonitor=false", "-c", f"safe.directory={git_dir.parent.as_posix()}",
            f"--git-dir={git_dir}", "cat-file", "--batch-all-objects", "--batch"]
    try:
        out = subprocess.run(argv, capture_output=True, timeout=300, check=True,
                             env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1"}).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    return out.decode("utf-8", errors="replace")


def _in_git(rel: str) -> str | None:
    """The repository dir (relative) if ``rel`` lies inside a ``.git`` directory."""
    parts = rel.split("/")
    return "/".join(parts[: parts.index(_VCS_DIR) + 1]) if _VCS_DIR in parts[:-1] else None


def dir_text(root: Path, max_bytes: int) -> tuple[str, list[str]]:
    """Concatenated text of a directory and the files that could not be checked. Git
    repositories are read through git (their files are compressed objects)."""
    parts, unchecked, total = [], [], 0
    if not root.is_dir():
        return "", []
    repos: dict[str, str | None] = {}
    for rel, path, kind in walk_tree(root):
        repo = _in_git(rel)
        if repo is not None:
            if repo not in repos:
                repos[repo] = text = git_text(root / repo)
                if text is None:
                    unchecked.append(repo)
                else:
                    parts.append(text)
                    total += len(text)
            continue
        text, checkable = file_text(path, max_bytes) if kind == FILE else (None, False)
        if not checkable or total > MAX_TASK_TEXT_BYTES:
            unchecked.append(rel)
        elif text:
            parts.append(text)
            total += len(text)
    return "\n".join(parts), unchecked


def _canonical_bytes(data: bytes) -> bytes:
    if not _is_text(data):
        return data
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return b"\n".join(line.rstrip() for line in lines).strip()


def file_hashes(root: Path, min_bytes: int) -> dict[str, str]:
    """sha256 (of the canonical content) -> relative path for files of at least ``min_bytes``."""
    out: dict[str, str] = {}
    for rel, path, kind in walk_tree(root):
        if kind == FILE and path.stat().st_size >= min_bytes:
            out[hashlib.sha256(_canonical_bytes(path.read_bytes())).hexdigest()] = rel
    return out


@dataclass(frozen=True)
class LeakageIndex:
    n: int
    min_file_bytes: int
    names: tuple[str, ...]
    grams: tuple[frozenset, ...]
    files: dict[str, str]  # sha256 -> name of the benchmark text

    @classmethod
    def build(cls, docs: Iterable[tuple[str, str]], n: int, files: dict[str, str] | None = None,
              min_file_bytes: int = 256) -> LeakageIndex:
        pairs = [(name, shingles(text, n)) for name, text in docs]
        return cls(n=n, min_file_bytes=min_file_bytes, names=tuple(p[0] for p in pairs),
                   grams=tuple(p[1] for p in pairs), files=dict(files or {}))

    @classmethod
    def from_texts_dir(cls, root: Path, n: int, min_file_bytes: int) -> LeakageIndex:
        """Every *.txt under ``root`` is one benchmark task text."""
        docs, files = [], {}
        for path in sorted(root.rglob("*.txt")):
            name = path.relative_to(root).as_posix()
            data = path.read_bytes()
            docs.append((name, _decode(data) or data.decode("utf-8", errors="replace")))
            if len(data) >= min_file_bytes:
                files[hashlib.sha256(_canonical_bytes(data)).hexdigest()] = name
        return cls.build(docs, n, files, min_file_bytes)

    def closest(self, text: str) -> tuple[float, str | None]:
        """Highest containment of any benchmark text in ``text``."""
        query = shingles(text, self.n)
        best, best_name = 0.0, None
        for name, grams in zip(self.names, self.grams):
            if len(grams) == 1 and len(next(iter(grams))) < self.n:
                continue  # shorter than one shingle: too generic to judge
            score = containment(grams, query)
            if score > best:
                best, best_name = score, name
        return round(best, 4), best_name

    def shared_files(self, workspace: Path) -> list[str]:
        mine = file_hashes(workspace, self.min_file_bytes)
        return [rel for d, rel in mine.items() if d in self.files]


def index_for(cfg: LeakageConfig, texts_dir: Path) -> LeakageIndex:
    return LeakageIndex.from_texts_dir(texts_dir, cfg.ngram, cfg.min_shared_file_bytes)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""


def _rubric_fields(task_dir: Path, min_tokens: int) -> list[str]:
    try:
        data = json.loads(_read(task_dir / "rubric.json") or "{}")
    except json.JSONDecodeError:
        return []
    values = []
    for item in data.get("items") or [] if isinstance(data, dict) else []:
        if isinstance(item, dict):
            values += [str(item.get("criterion", "")), str(item.get("guide", ""))]
    return [" ".join(t) for v in values if len(t := tokens(v)) >= min_tokens]


def _secret_problems(task_dir: Path, agent_texts: dict[str, str], cfg: LeakageConfig) -> list[str]:
    problems = []
    sim = _read(task_dir / "user_sim.md")
    fields = _rubric_fields(task_dir, cfg.secret_min_field_tokens)
    for label, text in {**agent_texts, **({"user_sim.md": sim} if sim else {})}.items():
        stream = f" {' '.join(tokens(text))} "
        leaked = [f for f in fields if f" {f} " in stream]
        if fields and len(leaked) / len(fields) > cfg.secret_containment:
            problems.append(f"{label} contains most of rubric.json ({len(leaked)}/{len(fields)} criteria)")
    if sim:
        grams = shingles(sim, cfg.secret_ngram)
        for label, text in agent_texts.items():
            if len(grams) > 1 and containment(grams, shingles(text, cfg.secret_ngram)) > cfg.secret_containment:
                problems.append(f"{label} contains most of user_sim.md")
    for secret in ("rubric.json", "user_sim.md"):
        digest = file_digest(task_dir / secret)
        if not digest:
            continue
        for top in ("workspace", "skills", "mcp"):
            for rel, path, kind in walk_tree(task_dir / top):
                if kind == FILE and file_digest(path) == digest:
                    problems.append(f"{top}/{rel} is a copy of {secret}")
    return problems


def check_task(task_dir: Path, index: LeakageIndex, cfg: LeakageConfig) -> dict[str, Any]:
    """Check one task; the record never names benchmark texts."""
    agent_texts = {"instruction.md": _read(task_dir / "instruction.md")}
    if (task_dir / "Dockerfile").is_file():
        agent_texts["Dockerfile"] = _read(task_dir / "Dockerfile")
    unchecked: list[str] = []
    for top in ("workspace", "skills", "mcp"):
        text, bad = dir_text(task_dir / top, cfg.max_text_file_bytes)
        agent_texts[top] = text
        unchecked += [f"{top}/{rel}" for rel in bad]
    everything = "\n".join([*agent_texts.values(), _read(task_dir / "user_sim.md"), _read(task_dir / "rubric.json")])
    score, _ = index.closest(everything)
    shared = [f"{top}/{rel}" for top in ("workspace", "skills", "mcp") for rel in index.shared_files(task_dir / top)]
    reasons = []
    if score > cfg.max_containment:
        reasons.append(f"too similar to a benchmark task (containment {score} > {cfg.max_containment})")
    if shared:
        reasons.append(f"reuses benchmark text verbatim: {shared[:5]}")
    if unchecked and not cfg.allow_unchecked_binaries:
        reasons.append(f"files that cannot be checked (provide a text version): {unchecked[:5]}")
    reasons += _secret_problems(task_dir, agent_texts, cfg)
    return {"passed": not reasons, "reasons": reasons, "max_containment": score, "unchecked_files": unchecked}


def screen_materials(root: Path, index: LeakageIndex, cfg: LeakageConfig,
                     skip: Iterable[str] = ("manifest.jsonl",)) -> dict[str, list[str]]:
    """Material, file by file (a git repository as one unit, read through git): path -> reasons
    (only flagged entries are listed)."""
    flagged: dict[str, list[str]] = {}
    skipped = set(skip)
    repos: set[str] = set()
    for rel, path, kind in walk_tree(root):
        repo = _in_git(rel)
        if repo is not None:
            if repo not in repos:
                repos.add(repo)
                text = git_text(root / repo)
                reasons = ["cannot be checked"] if text is None and not cfg.allow_unchecked_binaries else []
                if text and index.closest(text)[0] > cfg.max_containment:
                    reasons.append("too similar to a benchmark task")
                if reasons:
                    flagged[repo.rsplit("/", 1)[0] if "/" in repo else repo] = reasons
            continue
        if kind != FILE or rel.rsplit("/", 1)[-1] in skipped:
            continue
        text, checkable = file_text(path, cfg.max_text_file_bytes)
        reasons = []
        if not checkable and not cfg.allow_unchecked_binaries:
            reasons.append("cannot be checked")
        if text and index.closest(text)[0] > cfg.max_containment:
            reasons.append("too similar to a benchmark task")
        if hashlib.sha256(_canonical_bytes(path.read_bytes())).hexdigest() in index.files:
            reasons.append("is a benchmark text")
        if reasons:
            flagged[rel] = reasons
    return flagged


def text_problem(text: str, index: LeakageIndex, cfg: LeakageConfig) -> str | None:
    """Why a free text (feedback.md, a manifest note) must not reach an agent, or None."""
    score = index.closest(text)[0]
    return f"too similar to a benchmark task (containment {score} > {cfg.max_containment})" \
        if score > cfg.max_containment else None
