"""skill-review helper: approve or reject staging entries.

    python decide.py <library_root> <entry> approve|reject --note "<reason>"
    python decide.py <library_root> --from review_decisions.json

approve -> approved/<name>/ (refuses to replace an existing approved skill)
reject  -> rejected/<entry>/ (kept for the record)
The decision is recorded in the entry's _meta.json; spawn only assembles approved skills whose
_meta.json carries ``review.decision == "approve"`` and whose content is unchanged since.

``--from`` applies decisions written by a reviewer that worked on a copy of the staging area:
``[{"entry": "...", "decision": "approve", "note": "..."}]``.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path


def decide(root: Path, entry_name: str, decision: str, note: str, reviewer: str) -> str:
    if "/" in entry_name or "\\" in entry_name or entry_name.startswith(".") or not entry_name:
        raise ValueError(f"bad entry name {entry_name!r}")
    entry = root / "staging" / entry_name
    if not entry.is_dir():
        raise ValueError(f"no staging entry {entry_name!r}")
    meta_path = entry / "_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta["review"] = {"decision": decision, "note": note, "reviewer": reviewer, "at": time.time()}
    if decision == "approve":
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", str(meta.get("name") or entry_name)).strip("-") or entry_name
        target = root / "approved" / name
        if target.exists():
            raise ValueError(f"approved/{name} already exists: decide on a replacement with a human first")
    elif decision == "reject":
        target = root / "rejected" / entry_name
    else:
        raise ValueError(f"decision must be approve or reject, not {decision!r}")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(entry), str(target))
    return str(target)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("library_root")
    parser.add_argument("entry", nargs="?")
    parser.add_argument("decision", nargs="?", choices=["approve", "reject"])
    parser.add_argument("--note")
    parser.add_argument("--reviewer", default="review-agent")
    parser.add_argument("--from", dest="from_file", help="JSON list of {entry, decision, note}")
    args = parser.parse_args()
    root = Path(args.library_root)
    if args.from_file:
        items = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
    elif args.entry and args.decision and args.note:
        items = [{"entry": args.entry, "decision": args.decision, "note": args.note}]
    else:
        parser.error("give <entry> <decision> --note, or --from")
    results, failed = [], False
    for item in items:
        try:
            moved = decide(root, str(item["entry"]), str(item["decision"]), str(item.get("note") or ""), args.reviewer)
            results.append({"entry": item["entry"], "ok": True, "moved_to": moved})
        except (ValueError, KeyError) as exc:
            failed = True
            results.append({"entry": item.get("entry"), "ok": False, "error": str(exc)})
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
