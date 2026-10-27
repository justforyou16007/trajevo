"""skill-review helper: list entries waiting in the staging area.

    python skills/skill-review/scripts/list_staging.py <library_root>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main(root: str) -> int:
    staging = Path(root) / "staging"
    entries = []
    for entry in sorted(p for p in staging.glob("*") if p.is_dir()) if staging.exists() else []:
        meta_path = entry / "_meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
        files = sorted(p.relative_to(entry).as_posix() for p in entry.rglob("*") if p.is_file() and p.name != "_meta.json")
        entries.append({"entry": entry.name, "name": meta.get("name"), "role": meta.get("role"),
                        "hint": meta.get("hint"), "iter": meta.get("iter"), "files": files})
    print(json.dumps({"staging": str(staging), "entries": entries}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
