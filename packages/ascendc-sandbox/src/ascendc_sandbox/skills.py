"""Skills/reference-manual packing for `.cannbot/skills/` provisioning (never `.claude/skills/`)."""
from __future__ import annotations

import io
from pathlib import Path
import tarfile

EXCLUDED_SKILLS = frozenset({
    "tilelang2ascend-case-simplifier",
    "ascendc-case-simplifier",
    "tilelang2ascend-trace-recorder",
    "tilelang2ascendc-knowledge",
    "tilelang-op-test-design",
    "ascendc-testcase-design",
})


def pack_skills_directory(source: Path) -> bytes:
    """Pack a host `cannbot-skills` checkout or flat skills directory into the layout expected by
    `KernelSandbox._install_skills()` (`ops/<name>`, `community/ops/<name>`, or `local/<name>`),
    dereferencing internal symlinks and excluding retired/redundant skills."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as archive:
        if (source / "ops").is_dir() or (source / "community/ops").is_dir():
            for group in ("ops", "community/ops"):
                root = source / group
                if not root.is_dir():
                    continue
                for child in sorted(root.iterdir()):
                    if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                        archive.add(child, arcname=f"{group}/{child.name}")
            if (source / "scripts").exists():
                archive.add(source / "scripts", arcname="scripts")
        else:
            for child in sorted(source.iterdir()):
                if child.is_dir() and child.name not in EXCLUDED_SKILLS and "triton" not in child.name.lower():
                    archive.add(child, arcname=f"local/{child.name}")
    return buffer.getvalue()
