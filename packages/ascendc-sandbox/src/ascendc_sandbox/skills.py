"""Skills packing for `.claude/skills/` provisioning."""
from __future__ import annotations

import io
from pathlib import Path
import tarfile

EXCLUDED_SKILLS = frozenset({
    "tilelang2ascend-case-simplifier",
    "ascendc-case-simplifier",
})


def pack_skills_directory(source: Path) -> bytes:
    """Pack a host skills directory into the layout expected by `KernelSandbox._install_skills()`
    (`skills/<name>`, or legacy `ops/<name>` / `community/ops/<name>`), dereferencing internal
    symlinks and excluding case-simplifier skills."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as archive:
        if (source / "skills").is_dir():
            for child in sorted((source / "skills").iterdir()):
                if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                    archive.add(child, arcname=f"skills/{child.name}")
            if (source / "archive_tasks").is_dir():
                archive.add(source / "archive_tasks", arcname="archive_tasks")
        elif (source / "ops").is_dir() or (source / "community/ops").is_dir():
            for group in ("ops", "community/ops"):
                root = source / group
                if not root.is_dir():
                    continue
                for child in sorted(root.iterdir()):
                    if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                        archive.add(child, arcname=f"skills/{child.name}")
        else:
            for child in sorted(source.iterdir()):
                if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                    archive.add(child, arcname=f"skills/{child.name}")
    return buffer.getvalue()
