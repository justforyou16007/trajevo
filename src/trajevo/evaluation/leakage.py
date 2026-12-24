"""Check benchmark contamination and private verifier/solution/simulator content in public inputs."""
from __future__ import annotations

import hashlib
import bz2
import gzip
import html
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import tarfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trajevo.core.config import LeakageConfig

from trajevo.core.fsutil import FILE, file_digest, walk_tree

_CJK = "぀-ヿ㐀-䶿一-鿿豈-﫿가-힯"
_TOKEN = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
_PRINTABLE = re.compile(rb"[\x20-\x7e\t]{4,}")
_PRINTABLE_UTF16 = re.compile(rb"(?:[\x20-\x7e]\x00){4,}")
_TAG = re.compile(r"<[^>]+>")
_BREAK_TAG = re.compile(r"</?(?:w:p|w:br|w:tab|w:tc|a:p|a:br|text:p|text:h|text:line-break|text:tab|si|c|row)\b[^>]*>")
# compressed containers that cannot be opened here (wording inside them stays hidden)
_SEALED = {".7z", ".rar", ".zst", ".lz4", ".exe", ".dll", ".so"}
# compressed streams and archives: read member by member, as if unpacked
_STREAMS = {".gz": "gzip", ".tgz": "gzip", ".bz2": "bz2", ".xz": "lzma"}
_ARCHIVES = {".zip", ".tar", ".3mf", ".whl"}
_MAX_DEPTH = 3
# media and array data: compressed or numeric, no wording to compare; skipped like images
OPAQUE_DATA = {".npz", ".npy", ".parquet", ".feather", ".arrow", ".h5", ".hdf5", ".nc", ".fits", ".mat",
               ".mp4", ".mov", ".avi", ".mkv", ".webm", ".ogv", ".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus",
               ".m4a", ".aac", ".stl", ".ply", ".glb", ".fbx", ".3ds"}
_OFFICE = {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp"}
_VCS_DIR = ".git"
_IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".tif", ".tiff"}
MAX_TASK_TEXT_BYTES = 64 * 1024 * 1024
# Some task packages hand the solver the verifier's own self-check scripts, so the agent optimizes
# against the gate it is actually scored on. These files are public tooling, not answers; keep
# them out of the private-content comparison that protects the hidden test suite.
SHARED_VERIFIER_SCRIPTS = frozenset({
    "tests/measure.py",
    "tests/cases.py",
    "tests/compare.py",
    "tests/eval/evaluate_ascendc.sh",
    "tests/eval/verification_ascendc.py",
    "tests/eval/msprof_perf_summary.py",
})



def contains_benchmark_label(text: str, labels: list[str]) -> bool:
    normalized = "".join(tokens(text))
    return any("".join(tokens(label)) in normalized for label in labels if "".join(tokens(label)))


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


def _office_text(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            parts = sorted(name for name in archive.namelist() if name.lower().endswith((".xml", ".rels")))
            xml = " ".join(archive.read(name).decode("utf-8", errors="replace") for name in parts)
    except (zipfile.BadZipFile, OSError, KeyError):
        return None
    # paragraph / cell / break tags separate words; run tags inside a word (Word splits words
    # into runs freely) must not
    return html.unescape(_TAG.sub("", _BREAK_TAG.sub(" ", xml)))


def _pdf_text(data: bytes) -> tuple[str | None, bool]:
    """Text of a PDF with the optional ``pypdf`` package. Without pypdf, or for a broken PDF,
    it cannot be checked; a PDF without a text layer (a scan) is images only, skipped like images."""
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return None, False
    try:
        text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    except Exception:  # noqa: BLE001 - a broken PDF is simply unreadable
        return None, False
    return (text if text.strip() else None), True


def _strings(data: bytes) -> str:
    """Printable runs of a binary, ASCII and UTF-16LE (what ``strings`` shows)."""
    runs = [m.decode("ascii") for m in _PRINTABLE.findall(data)]
    runs += [m.decode("utf-16-le") for m in _PRINTABLE_UTF16.findall(data)]
    return "\n".join(runs)


def _unpack(name: str, data: bytes, max_bytes: int) -> list[tuple[str, bytes]] | None:
    """Members of a compressed stream or an archive (name, bytes), None if it cannot be read or
    unpacks to more than ``max_bytes``."""
    suffix = Path(name).suffix.lower()
    try:
        if suffix in _STREAMS:
            module = {"gzip": gzip, "bz2": bz2, "lzma": lzma}[_STREAMS[suffix]]
            with module.open(io.BytesIO(data)) as stream:
                inner = stream.read(max_bytes + 1)
            inner_name = name[: -len(suffix)] + (".tar" if suffix == ".tgz" else "")
            return None if len(inner) > max_bytes else [(inner_name, inner)]
        if zipfile.is_zipfile(io.BytesIO(data)):
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                infos = [i for i in archive.infolist() if not i.is_dir()]
                if sum(i.file_size for i in infos) > max_bytes:
                    return None
                return [(i.filename, archive.read(i)) for i in infos]
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            members = [m for m in archive.getmembers() if m.isfile()]
            if sum(m.size for m in members) > max_bytes:
                return None
            return [(m.name, archive.extractfile(m).read()) for m in members]  # type: ignore[union-attr]
    except (OSError, EOFError, ValueError, zipfile.BadZipFile, tarfile.TarError, KeyError):
        return None


def data_text(name: str, data: bytes, max_bytes: int, depth: int = 0) -> tuple[str | None, bool]:
    """(text, checkable) of a file's content; ``name`` gives its format."""
    suffix = Path(name).suffix.lower()
    if suffix in _IMAGES or suffix in OPAQUE_DATA:
        return None, True
    if suffix == ".pdf":
        return _pdf_text(data)
    if suffix in _OFFICE:
        text = _office_text(data)
        return text, text is not None
    if suffix in _STREAMS or suffix in _ARCHIVES:
        members = _unpack(name, data, max_bytes) if depth < _MAX_DEPTH else None
        if members is None:
            return None, False
        read = [data_text(member, content, max_bytes, depth + 1) for member, content in members]
        texts = [text for text, _ in read if text]
        return ("\n".join(texts) or None), all(ok for _, ok in read)
    if suffix in _SEALED:
        return None, False
    text = _decode(data)
    return (text, True) if text is not None else ((_strings(data) or None), True)


def file_text(path: Path, max_bytes: int) -> tuple[str | None, bool]:
    """(text, checkable) of a file: see the module docstring for what is read how."""
    suffix = path.suffix.lower()
    if suffix in _IMAGES or suffix in OPAQUE_DATA:
        return None, True
    if path.stat().st_size > max_bytes:
        return None, False
    return data_text(path.name, path.read_bytes(), max_bytes)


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

    def nearest(self, text: str) -> tuple[float, str | None]:
        """Highest share of ``text`` found in one benchmark text: a short description that repeats
        one task is close to it even though it covers little of it."""
        query = shingles(text, self.n)
        best, best_name = 0.0, None
        for name, grams in zip(self.names, self.grams):
            score = containment(query, grams)
            if score > best:
                best, best_name = score, name
        return round(best, 4), best_name

    def shared_files(self, workspace: Path) -> list[str]:
        mine = file_hashes(workspace, self.min_file_bytes)
        return [rel for d, rel in mine.items() if d in self.files]

    def copied_span(self, text: str, min_tokens: int = 20) -> bool:
        """Catch a long copied phrase even when it is a small fraction of a large source task."""
        words = tokens(text)
        ordered = [tuple(words[i:i + self.n]) for i in range(len(words) - self.n + 1)]
        query, needed = set(ordered), max(min_tokens, self.n) - self.n + 1
        for source in self.grams:
            shared = query & source
            if len(shared) < needed:
                continue
            consecutive = 0
            for gram in ordered:
                consecutive = consecutive + 1 if gram in shared else 0
                if consecutive >= needed:
                    return True
        return False


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""


def _private_texts(task: Path, cfg: LeakageConfig, private_paths: Iterable[str] = (),
                   public_paths: Iterable[str] = ()) -> dict[str, str]:
    """What the agent must not have seen. `public_paths` names parts of `tests/` that the agent was
    given on purpose: a task may keep an unalterable copy of what it showed the agent, so that what
    it is judged against is not something it could edit."""
    open_ = tuple(public_paths)
    private = {name: _read(task / name) for name in ("persona.md", "user_prompt.md", *private_paths)}
    for top in ("tests", "solution"):
        for rel, path, kind in walk_tree(task / top):
            name = f"{top}/{rel}"
            if name in SHARED_VERIFIER_SCRIPTS:
                continue
            if kind == FILE and not any(name == part or name.startswith(part.rstrip("/") + "/") for part in open_):
                text, _ = file_text(path, cfg.max_text_file_bytes)
                if text:
                    private[name] = text
    return {name: text for name, text in private.items() if text.strip()}


def _secret_problems(task_dir: Path, agent_texts: dict[str, str], cfg: LeakageConfig,
                     private_paths: Iterable[str] = (), public_paths: Iterable[str] = ()) -> list[str]:
    problems = []
    environment = {file_digest(path): rel for rel, path, kind in walk_tree(task_dir / "environment") if kind == FILE}
    public = {label: shingles(text, cfg.secret_ngram) for label, text in agent_texts.items()}
    streams = {label: " " + " ".join(tokens(text)) + " " for label, text in agent_texts.items()}

    def strings(value: object) -> list[str]:
        if isinstance(value, str):
            return [value] if len(tokens(value)) >= cfg.secret_min_field_tokens else []
        if isinstance(value, dict):
            return [s for v in value.values() for s in strings(v)]
        if isinstance(value, list):
            return [s for v in value for s in strings(v)]
        return []
    for name, text in _private_texts(task_dir, cfg, private_paths, public_paths).items():
        try:
            fields = strings(json.loads(text))
        except (ValueError, TypeError):
            fields = []
        # Expected state repeats the keys, identifiers and statuses of the data it starts from; in
        # JSON only the longer values are evidence of a copy.
        grams = shingles(" ".join(fields), cfg.secret_ngram) if fields else shingles(text, cfg.secret_ngram)
        if len(tokens(text)) < cfg.secret_min_field_tokens:
            continue
        for label in agent_texts:
            copied = len(grams) > 1 and containment(grams, public[label]) > cfg.secret_containment
            stream = streams[label]
            if fields and sum(" " + " ".join(tokens(f)) + " " in stream for f in fields) / len(fields) > cfg.secret_containment:
                copied = True
            if copied:
                problems.append(f"{label} contains most of {name}")
        if (digest := file_digest(task_dir / name)) in environment:
            problems.append(f"environment/{environment[digest]} is a copy of {name}")
    return problems


def _copied(texts: dict[str, str], shared: list[str], unchecked: list[str], index: LeakageIndex, cfg: LeakageConfig,
            label: str = "") -> tuple[float, list[str]]:
    """The copy policy every checked piece of work shares: no benchmark labels in any file, not too
    much of an original, no long verbatim span, no original file reused, no file that cannot be read.
    Returns the closest containment and the reasons it fails."""
    prefix = f"{label}: " if label else ""
    all_text = "\n".join(texts.values())
    score, _ = index.closest(all_text)
    reasons = [f"{name}: benchmark labels belong in host provenance, not authored content"
               for name, text in texts.items() if contains_benchmark_label(text, cfg.source_labels)]
    if score > cfg.max_containment:
        reasons.append(f"{prefix}too similar to a benchmark task (containment {score} > {cfg.max_containment})")
    elif index.copied_span(all_text):
        reasons.append(f"{prefix}copies a long verbatim span from a benchmark task")
    if shared:
        reasons.append(f"{prefix}reuses benchmark text verbatim: {shared[:5]}")
    if unchecked and not cfg.allow_unchecked_binaries:
        reasons.append(f"{prefix}files that cannot be checked (provide a text version): {unchecked[:5]}")
    return score, reasons


def check_task(task_dir: Path, index: LeakageIndex, cfg: LeakageConfig, private_paths: Iterable[str] = (),
               public_paths: Iterable[str] = ()) -> dict[str, Any]:
    agent_texts = {"instruction.md": _read(task_dir / "instruction.md"),
                   "task.toml": _read(task_dir / "task.toml")}
    public, unchecked = dir_text(task_dir / "environment", cfg.max_text_file_bytes)
    agent_texts["environment"] = public
    private = _private_texts(task_dir, cfg, private_paths, public_paths)
    extra = {}
    for relative, path, kind in walk_tree(task_dir):
        if kind == FILE and relative.split("/")[0] not in ("environment", "tests", "solution") and relative not in agent_texts and relative not in private:
            text, _ = file_text(path, cfg.max_text_file_bytes)
            if text:
                extra[relative] = text
    score, reasons = _copied({**agent_texts, **private, **extra}, index.shared_files(task_dir / "environment"),
                             unchecked, index, cfg)
    reasons += _secret_problems(task_dir, agent_texts, cfg, private_paths, public_paths)
    return {"passed": not reasons, "reasons": reasons, "max_containment": score,
            "unchecked_files": [f"environment/{p}" for p in unchecked]}


def check_harness_task(task_dir: Path, environment_dir: Path, index: LeakageIndex, cfg: LeakageConfig) -> dict[str, Any]:
    """The same checks for a harness task: what the agent can see is its system prompt, its
    instruction, the seed data and the environment; the persona, solution and tests are private."""
    agent_texts = {name: _read(task_dir / name) for name in ("instruction.md", "system.md")}
    seed, unchecked = dir_text(task_dir / "seed", cfg.max_text_file_bytes)
    environment, more = dir_text(environment_dir, cfg.max_text_file_bytes)
    agent_texts.update(seed=seed, environment=environment)
    private = {name: _read(task_dir / name) for name in ("persona.md", "solution.json")}
    for rel, path, kind in walk_tree(task_dir / "tests"):
        if kind == FILE:
            text, _ = file_text(path, cfg.max_text_file_bytes)
            private[f"tests/{rel}"] = text or ""
    private = {name: text for name, text in private.items() if text.strip()}
    unchecked = [f"seed/{name}" for name in unchecked] + [f"environment/{name}" for name in more]
    score, reasons = _copied({**agent_texts, **private, "task.json": _read(task_dir / "task.json")},
                             index.shared_files(task_dir) + index.shared_files(environment_dir), unchecked, index, cfg)
    visible = {"instruction.md": agent_texts["instruction.md"], "system.md": agent_texts["system.md"], "seed": seed}
    for name, text in private.items():
        if name.startswith("tests/") and name.endswith(".py"):
            continue  # code shares identifiers and statuses with the data it checks; its strings are checked as data
        grams = shingles(text, cfg.secret_ngram)
        if len(tokens(text)) < cfg.secret_min_field_tokens or len(grams) < 2:
            continue
        for label, public in visible.items():
            if public and containment(grams, shingles(public, cfg.secret_ngram)) > cfg.secret_containment:
                reasons.append(f"{label} contains most of {name}")
    return {"passed": not reasons, "reasons": reasons, "max_containment": score, "unchecked_files": unchecked}


def check_material(directory: Path, label: str, index: LeakageIndex, cfg: LeakageConfig) -> list[str]:
    """Why material a task is built on (a Harbor base image's context) repeats an original, if it
    does: the same copy checks as the task's own visible files."""
    text, unchecked = dir_text(directory, cfg.max_text_file_bytes)
    return _copied({label: text}, index.shared_files(directory), unchecked, index, cfg, label)[1]
