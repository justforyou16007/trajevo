"""Keep generated tasks away from eval tasks.

Two checks, both run in code only (eval content is never shown to an agent):
- containment: the fraction of an eval task's word shingles (its instruction and its rubric,
  each on its own) that appear anywhere in a generated task (instruction, rubric, workspace
  text). Unlike Jaccard, padding a copied eval task with extra text does not lower the score.
- identical files: any sufficiently large file of an eval workspace reused verbatim (text
  files are compared after normalising line endings and trailing whitespace).

Eval texts shorter than one shingle are skipped: a phrase like "Fix the failing tests" is too
generic to count as leakage.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_WORD = re.compile(r"\w+")
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024
MAX_TASK_TEXT_BYTES = 16 * 1024 * 1024


def shingles(text: str, n: int) -> frozenset[tuple[str, ...]]:
    words = _WORD.findall(text.lower())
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
    return b"\0" not in data[:4096]


def _rubric_text(path: Path) -> str:
    """Only the prose of a rubric; JSON keys would make every pair of rubrics look alike."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(raw)
        items = data.get("items") or []
        fields = [data.get("title", ""), data.get("summary", "")]
        fields += [f"{i.get('text', '')}\n{i.get('how_to_verify', '')}" for i in items if isinstance(i, dict)]
        return "\n".join(str(f) for f in fields)
    except (json.JSONDecodeError, AttributeError):
        return raw


def task_text(task_dir: Path, include_workspace: bool) -> str:
    """Instruction + rubric prose (+ workspace text files) of a task directory."""
    parts = []
    if (task_dir / "instruction.md").exists():
        parts.append((task_dir / "instruction.md").read_text(encoding="utf-8", errors="replace"))
    if (task_dir / "rubric.json").exists():
        parts.append(_rubric_text(task_dir / "rubric.json"))
    if (task_dir / "setup.sh").exists():
        parts.append((task_dir / "setup.sh").read_text(encoding="utf-8", errors="replace"))
    total = sum(len(p) for p in parts)
    if include_workspace and (task_dir / "workspace").is_dir():
        for path in sorted(p for p in (task_dir / "workspace").rglob("*") if p.is_file() and not p.is_symlink()):
            if path.stat().st_size > MAX_TEXT_FILE_BYTES or total > MAX_TASK_TEXT_BYTES:
                continue
            data = path.read_bytes()
            if _is_text(data):
                parts.append(data.decode("utf-8", errors="replace"))
                total += len(data)
    return "\n".join(parts)


def _canonical_bytes(data: bytes) -> bytes:
    if not _is_text(data):
        return data
    lines = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
    return b"\n".join(line.rstrip() for line in lines).strip()


def file_hashes(workspace: Path, min_bytes: int) -> dict[str, str]:
    """sha256 (of the canonical content) -> relative path for files of at least ``min_bytes``."""
    out: dict[str, str] = {}
    if not workspace.is_dir():
        return out
    for path in sorted(p for p in workspace.rglob("*") if p.is_file() and not p.is_symlink()):
        if path.stat().st_size >= min_bytes:
            digest = hashlib.sha256(_canonical_bytes(path.read_bytes())).hexdigest()
            out[digest] = path.relative_to(workspace).as_posix()
    return out


@dataclass(frozen=True)
class LeakageIndex:
    n: int
    min_file_bytes: int
    names: tuple[str, ...]
    grams: tuple[frozenset, ...]
    files: dict[str, str]  # sha256 -> "<eval task>/<relative path>"

    @classmethod
    def build(cls, docs: Iterable[tuple[str, str]], n: int, files: dict[str, str] | None = None,
              min_file_bytes: int = 256) -> LeakageIndex:
        pairs = [(name, shingles(text, n)) for name, text in docs]
        return cls(
            n=n,
            min_file_bytes=min_file_bytes,
            names=tuple(p[0] for p in pairs),
            grams=tuple(p[1] for p in pairs),
            files=dict(files or {}),
        )

    @classmethod
    def from_task_dirs(cls, tasks: Iterable[tuple[str, Path]], n: int, min_file_bytes: int) -> LeakageIndex:
        """Instruction and rubric are indexed separately, so copying just one of them is caught."""
        docs, files = [], {}
        for name, task_dir in tasks:
            if (task_dir / "instruction.md").exists():
                docs.append((f"{name}:instruction", (task_dir / "instruction.md").read_text(encoding="utf-8", errors="replace")))
            if (task_dir / "rubric.json").exists():
                docs.append((f"{name}:rubric", _rubric_text(task_dir / "rubric.json")))
            for digest, rel in file_hashes(task_dir / "workspace", min_file_bytes).items():
                files[digest] = f"{name}/{rel}"
        return cls.build(docs, n, files, min_file_bytes)

    def closest(self, text: str) -> tuple[float, str | None]:
        """Highest containment of any eval task part in ``text``."""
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
        return [f"{rel} == {self.files[d]}" for d, rel in mine.items() if d in self.files]
