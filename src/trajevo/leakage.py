"""Keep generated tasks away from the benchmark and keep judging material out of workspaces.

``trajevo leakage`` writes ``<task>/leakage.json``. The record is bound to the task's content
digest and to the index (benchmark texts + settings), so any later change invalidates it;
``trajevo bundle`` and ``trajevo export`` refuse tasks without a current, passing record.

Checks (code only; benchmark texts never enter an agent's input):
- benchmark containment: the share of a benchmark text's shingles found anywhere in the task
  (instruction, rubric prose, user_sim.md, workspace text). Padding cannot dilute it.
- identical files: a benchmark text reused as a workspace file (line endings normalised).
- judging material: the workspace and instruction.md (both shipped) and user_sim.md must not
  carry most of the rubric's fields as whole token runs (survives re-serialisation); the
  shipped files must not carry most of user_sim.md. Whether a single requirement may be
  repeated in the instruction is the validate reviewer's call.

Tokens are latin/digit words and single CJK characters, so Chinese text is shingled per
character. Office documents (docx/xlsx/pptx/od*) are read via all their XML parts; git
repositories via git (every object, so history cannot hide anything); text files may be UTF-8
or GB18030; other files (PDFs, archives, anything with NUL bytes) cannot be read and make the
check fail unless ``leakage.allow_unchecked_binaries`` is set.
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
from trajevo.storage import FILE, file_digest, read_json, task_digest, walk_tree, write_json

RECORD = "leakage.json"
_CJK = "぀-ヿ㐀-䶿一-鿿豈-﫿가-힯"
_TOKEN = re.compile(rf"[{_CJK}]|[^\W_{_CJK}]+")
_TAG = re.compile(r"<[^>]+>")
_BREAK_TAG = re.compile(r"</?(?:w:p|w:br|w:tab|w:tc|a:p|a:br|text:p|text:h|text:line-break|text:tab|si|c|row)\b[^>]*>")
_KNOWN_BINARIES = {".pdf", ".zip", ".gz", ".tar", ".7z", ".rar", ".doc", ".xls", ".ppt", ".exe", ".dll", ".so"}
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
    """Text of a file, or None for binaries (any NUL byte, or neither UTF-8 nor GB18030)."""
    if not _is_text(data):
        return None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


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


def file_text(path: Path, max_bytes: int) -> tuple[str | None, bool]:
    """(text, checkable). Images are skipped as checkable; unreadable files are not checkable."""
    suffix = path.suffix.lower()
    if suffix in _IMAGES:
        return None, True
    if suffix in _OFFICE:
        text = _office_text(path)
        return text, text is not None
    if suffix in _KNOWN_BINARIES or path.stat().st_size > max_bytes:
        return None, False
    text = _decode(path.read_bytes())
    return text, text is not None


def _rubric_values(raw: str) -> list[str]:
    try:
        data = json.loads(raw)
        values = [data.get("title", ""), data.get("summary", "")]
        for item in data.get("items") or []:
            if isinstance(item, dict):
                values += [item.get("text", ""), item.get("how_to_verify", "")]
        return [str(v) for v in values if str(v).strip()]
    except (json.JSONDecodeError, AttributeError):
        return [line for line in raw.splitlines() if line.strip()]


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


def workspace_text(workspace: Path, max_bytes: int) -> tuple[str, list[str]]:
    """Concatenated text of the workspace and the files that could not be checked.

    Git repositories are read through git (their files are compressed objects)."""
    parts, unchecked, total = [], [], 0
    if not workspace.is_dir():
        return "", []
    repos: dict[str, str | None] = {}
    for rel, path, kind in walk_tree(workspace):
        repo = _in_git(rel)
        if repo is not None:
            if repo not in repos:
                repos[repo] = text = git_text(workspace / repo)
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


def task_text(task_dir: Path, max_bytes: int) -> tuple[str, list[str]]:
    """Instruction + rubric prose + user_sim.md + workspace text, and unchecked workspace files."""
    parts = []
    if (task_dir / "instruction.md").exists():
        parts.append((task_dir / "instruction.md").read_text(encoding="utf-8", errors="replace"))
    if (task_dir / "rubric.json").exists():
        parts.append("\n".join(_rubric_values((task_dir / "rubric.json").read_text(encoding="utf-8", errors="replace"))))
    if (task_dir / "user_sim.md").exists():
        parts.append((task_dir / "user_sim.md").read_text(encoding="utf-8", errors="replace"))
    text, unchecked = workspace_text(task_dir / "workspace", max_bytes)
    return "\n".join([*parts, text]), unchecked


def _canonical_bytes(data: bytes) -> bytes:
    if not _is_text(data):
        return data
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return b"\n".join(line.rstrip() for line in lines).strip()


def file_hashes(workspace: Path, min_bytes: int) -> dict[str, str]:
    """sha256 (of the canonical content) -> relative path for files of at least ``min_bytes``."""
    out: dict[str, str] = {}
    for rel, path, kind in walk_tree(workspace):
        if kind == FILE and path.stat().st_size >= min_bytes:
            digest = hashlib.sha256(_canonical_bytes(path.read_bytes())).hexdigest()
            out[digest] = rel
    return out


def _text_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.txt"))


def index_identity(root: Path, n: int, min_file_bytes: int) -> str:
    """Identity of the index built from ``root`` (names and contents), without building it."""
    identity = hashlib.sha256(f"n={n};min={min_file_bytes}\n".encode())
    for path in _text_files(root):
        identity.update(path.relative_to(root).as_posix().encode() + b"\0" + bytes.fromhex(file_digest(path)))
    return identity.hexdigest()


@dataclass(frozen=True)
class LeakageIndex:
    n: int
    min_file_bytes: int
    names: tuple[str, ...]
    grams: tuple[frozenset, ...]
    files: dict[str, str]  # sha256 -> name of the benchmark text
    digest: str = ""  # identity of the index (texts + settings)

    @classmethod
    def build(cls, docs: Iterable[tuple[str, str]], n: int, files: dict[str, str] | None = None,
              min_file_bytes: int = 256, digest: str = "") -> LeakageIndex:
        pairs = [(name, shingles(text, n)) for name, text in docs]
        return cls(n=n, min_file_bytes=min_file_bytes, names=tuple(p[0] for p in pairs),
                   grams=tuple(p[1] for p in pairs), files=dict(files or {}), digest=digest)

    @classmethod
    def from_texts_dir(cls, root: Path, n: int, min_file_bytes: int) -> LeakageIndex:
        """Every *.txt under ``root`` is one benchmark task text."""
        docs, files = [], {}
        for path in _text_files(root):
            name = path.relative_to(root).as_posix()
            data = path.read_bytes()
            docs.append((name, data.decode("utf-8", errors="replace")))
            if len(data) >= min_file_bytes:
                files[hashlib.sha256(_canonical_bytes(data)).hexdigest()] = name
        return cls.build(docs, n, files, min_file_bytes, index_identity(root, n, min_file_bytes))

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


def settings_digest(index: LeakageIndex, cfg: LeakageConfig) -> str:
    """The index identity plus every setting that changes a verdict."""
    return _settings_digest(index.digest, cfg)


def _settings_digest(identity: str, cfg: LeakageConfig) -> str:
    return hashlib.sha256(f"{identity}|{cfg.model_dump_json()}".encode()).hexdigest()


def _rubric_problems(label: str, text: str, fields: list[str], cfg: LeakageConfig) -> list[str]:
    stream = f" {' '.join(tokens(text))} "
    leaked = [f for f in fields if f" {f} " in stream]
    if fields and len(leaked) / len(fields) > cfg.secret_containment:
        return [f"{label} contains most of rubric.json ({len(leaked)}/{len(fields)} fields)"]
    return []


def secret_leaks(task_dir: Path, cfg: LeakageConfig) -> list[str]:
    """Nothing that crosses to the generation side (workspace, instruction.md) may carry the
    rubric or the simulated user's script; user_sim.md must not carry the rubric either."""
    workspace, _ = workspace_text(task_dir / "workspace", cfg.max_text_file_bytes)
    shipped = {"workspace": workspace}
    if (task_dir / "instruction.md").exists():
        shipped["instruction.md"] = (task_dir / "instruction.md").read_text(encoding="utf-8", errors="replace")
    user_sim = task_dir / "user_sim.md"
    sim_text = user_sim.read_text(encoding="utf-8", errors="replace") if user_sim.exists() else None
    problems = []
    rubric = task_dir / "rubric.json"
    if rubric.exists():
        fields = [" ".join(t) for v in _rubric_values(rubric.read_text(encoding="utf-8", errors="replace"))
                  if len(t := tokens(v)) >= cfg.secret_min_field_tokens]
        targets = {**shipped, **({"user_sim.md": sim_text} if sim_text is not None else {})}
        for label, text in targets.items():
            problems.extend(_rubric_problems(label, text, fields, cfg))
    if sim_text is not None:
        grams = shingles(sim_text, cfg.secret_ngram)
        for label, text in shipped.items():
            if len(grams) > 1 and containment(grams, shingles(text, cfg.secret_ngram)) > cfg.secret_containment:
                problems.append(f"{label} contains most of user_sim.md")
    for secret in (rubric, user_sim):
        if secret.exists():
            digest = file_digest(secret)
            for rel, path, kind in walk_tree(task_dir / "workspace"):
                if kind == FILE and file_digest(path) == digest:
                    problems.append(f"workspace/{rel} is a copy of {secret.name}")
    return problems


def check_task(task_dir: Path, index: LeakageIndex, cfg: LeakageConfig) -> dict[str, Any]:
    """Check one task and return the record (benchmark names are never written down)."""
    text, unchecked = task_text(task_dir, cfg.max_text_file_bytes)
    score, closest = index.closest(text)
    shared = index.shared_files(task_dir / "workspace")
    reasons = []
    if score > cfg.max_containment:
        reasons.append(f"too similar to a benchmark task (containment {score} > {cfg.max_containment})")
    if shared:
        reasons.append(f"workspace reuses benchmark text verbatim: {shared[:5]}")
    if unchecked and not cfg.allow_unchecked_binaries:
        reasons.append(f"workspace files that cannot be checked (provide a text version or allow it): {unchecked[:5]}")
    reasons.extend(secret_leaks(task_dir, cfg))
    return {
        "passed": not reasons,
        "reasons": reasons,
        "max_containment": score,
        "matched": closest is not None and score > 0,
        "unchecked_files": unchecked,
        "n_index_docs": len(index.names),
        "index_sha256": settings_digest(index, cfg),
        "task_sha256": task_digest(task_dir),
    }


CORPUS_RECORD = ".leakage.json"
CORPUS_INDEX = "index.jsonl"  # corpus-ingest bookkeeping, not material


def check_corpus(root: Path, index: LeakageIndex, cfg: LeakageConfig) -> dict[str, Any]:
    """Screen collected material before build may use it: every file is checked on its own
    against the benchmark (containment, identical text). Files that fail, or cannot be read,
    are listed so the collector can quarantine them; benchmark names are never written down.
    (Tasks built from the corpus are checked again as a whole by ``check_task``.)"""
    files: dict[str, dict[str, Any]] = {}
    for rel, path, kind in walk_tree(root):
        if rel in (CORPUS_RECORD, CORPUS_INDEX) or kind != FILE:
            continue
        text, checkable = file_text(path, cfg.max_text_file_bytes)
        reasons = []
        if not checkable and not cfg.allow_unchecked_binaries:
            reasons.append("cannot be checked (provide a text version)")
        if text:
            score, _ = index.closest(text)
            if score > cfg.max_containment:
                reasons.append(f"too similar to a benchmark task (containment {score})")
        if hashlib.sha256(_canonical_bytes(path.read_bytes())).hexdigest() in index.files:
            reasons.append("is a benchmark text")
        files[rel] = {"sha256": file_digest(path), "passed": not reasons, "reasons": reasons}
    return {"passed": all(f["passed"] for f in files.values()), "index_sha256": settings_digest(index, cfg),
            "flagged": sorted(rel for rel, f in files.items() if not f["passed"]), "files": files}


def write_record(task_dir: Path, record: dict[str, Any]) -> None:
    write_json(task_dir / RECORD, record)


def record_problem(task_dir: Path, index_digest: str | None = None) -> str | None:
    """None if the task has a passing record for its current content (and index); else why not."""
    path = task_dir / RECORD
    if not path.exists():
        return "no leakage record (run `trajevo leakage`)"
    try:
        record = read_json(path)
    except (json.JSONDecodeError, OSError) as exc:
        return f"unreadable leakage record: {exc}"
    if not record.get("passed"):
        return f"leakage check failed: {record.get('reasons')}"
    if record.get("task_sha256") != task_digest(task_dir):
        return "task changed after its leakage check (re-run `trajevo leakage`)"
    if index_digest is not None and record.get("index_sha256") != index_digest:
        return "the benchmark index or leakage settings changed since the check (re-run `trajevo leakage`)"
    return None


def current_digest(config: Any) -> str:
    """Settings digest for the configured index (``config`` is a trajevo Config). Cheap: it
    hashes the benchmark texts but does not build the index."""
    cfg = config.leakage
    return _settings_digest(index_identity(config.require_task_texts(), cfg.ngram, cfg.min_shared_file_bytes), cfg)
