"""Run directory layout, stage markers and small file helpers."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    """Atomic write so a crash never leaves a half-written marker or result."""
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
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    tmp = path.with_name(f".{path.name}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1
    os.replace(tmp, path)
    return count


def copy_tree(src: Path, dst: Path) -> None:
    """Replace ``dst`` with a copy of ``src``. Symlinks are copied as links, never followed."""
    if dst.exists():
        shutil.rmtree(dst)
    if src.exists():
        shutil.copytree(src, dst, symlinks=True)
    else:
        dst.mkdir(parents=True)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


@dataclass(frozen=True)
class RunLayout:
    """Paths for one iteration under ``run_root/iter_NNN``."""

    run_root: Path
    iteration: int

    @property
    def iter_dir(self) -> Path:
        return self.run_root / f"iter_{self.iteration:03d}"

    @property
    def feedback_dir(self) -> Path:
        return self.iter_dir / "feedback"

    @property
    def design_dir(self) -> Path:
        return self.iter_dir / "design"

    @property
    def tasks_dir(self) -> Path:
        return self.iter_dir / "tasks"

    @property
    def curate_dir(self) -> Path:
        return self.iter_dir / "curate"

    @property
    def export_dir(self) -> Path:
        return self.iter_dir / "export"

    @property
    def eval_dir(self) -> Path:
        return self.iter_dir / "eval"

    def task_dir(self, task_id: str) -> Path:
        return self.tasks_dir / task_id

    def previous(self) -> RunLayout | None:
        return RunLayout(self.run_root, self.iteration - 1) if self.iteration > 0 else None

    # --- stage markers -------------------------------------------------
    def _marker(self, stage: str) -> Path:
        return self.iter_dir / ".stages" / f"{stage}.done"

    def stage_done(self, stage: str) -> bool:
        return self._marker(stage).exists()

    def mark_done(self, stage: str, summary: dict[str, Any]) -> None:
        stamp = datetime.now(timezone.utc).isoformat()
        write_json(self._marker(stage), {"stage": stage, "finished_at": stamp, "summary": summary})

    def stage_summary(self, stage: str) -> dict[str, Any] | None:
        marker = self._marker(stage)
        return read_json(marker)["summary"] if marker.exists() else None

    def clear_stage(self, stage: str) -> None:
        self._marker(stage).unlink(missing_ok=True)


def list_task_dirs(root: Path) -> list[Path]:
    """Task directories are the immediate children holding a rubric.json."""
    if not root.exists():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "rubric.json").exists())
