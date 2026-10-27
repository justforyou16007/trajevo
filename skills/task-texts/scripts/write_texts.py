"""task-texts helper: write {"id", "text"} JSONL rows as <task_texts_dir>/<id>.txt files.

    python skills/task-texts/scripts/write_texts.py tasks.jsonl <task_texts_dir>
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path


def safe_name(task_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id).strip("-.") or "task"
    if cleaned != task_id:
        cleaned = f"{cleaned[:60]}-{hashlib.sha1(task_id.encode('utf-8')).hexdigest()[:8]}"
    return cleaned


def main(source: str, target: str) -> int:
    out = Path(target)
    out.mkdir(parents=True, exist_ok=True)
    written = conflicts = 0
    for line in Path(source).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        path = out / f"{safe_name(str(row['id']))}.txt"
        text = str(row["text"]).strip() + "\n"
        if path.exists() and path.read_text(encoding="utf-8") != text:
            print(f"conflict: {path} already exists with different content", file=sys.stderr)
            conflicts += 1
            continue
        path.write_text(text, encoding="utf-8")
        written += 1
    print(json.dumps({"written": written, "conflicts": conflicts, "dir": str(out)}))
    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
