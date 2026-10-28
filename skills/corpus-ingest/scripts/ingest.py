"""corpus-ingest helper: add a collected batch to the corpus, quarantine flagged files, search.

    python skills/corpus-ingest/scripts/ingest.py add <batch dir> <corpus dir>
    python skills/corpus-ingest/scripts/ingest.py quarantine <corpus dir>
    python skills/corpus-ingest/scripts/ingest.py find <corpus dir> [--domain D] [--type T] [--direction X]

``index.jsonl`` is append-only and written only by this script.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
import time
from pathlib import Path

INDEX, MANIFEST, LEAKAGE = "index.jsonl", "manifest.jsonl", ".leakage.json"
TEXT_SUFFIXES = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".html", ".htm", ".py", ".sql"}
PII = {"email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "cn_mobile": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
       "cn_id": re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")}


def _safe(part: str) -> str:
    return re.sub(r"[^\w.-]+", "-", part, flags=re.UNICODE).strip("-.") or "x"


def _rows(corpus: Path) -> list[dict]:
    path = corpus / INDEX
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append(corpus: Path, row: dict) -> None:
    with (corpus / INDEX).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _normalized(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return data
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
            return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
        except UnicodeDecodeError:
            continue
    return data


def add(batch: Path, corpus: Path) -> dict:
    corpus.mkdir(parents=True, exist_ok=True)
    known = {r["sha256"] for r in _rows(corpus) if "sha256" in r}
    report = {"added": [], "duplicates": [], "rejected": [], "pii": {}}
    manifest = batch / MANIFEST
    if not manifest.is_file():
        raise SystemExit(f"{manifest} is missing")
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        rel = str(row.get("file", ""))
        src = batch / rel
        if not rel or ".." in Path(rel).parts or Path(rel).is_absolute() or ":" in rel or not src.is_file():
            report["rejected"].append({"file": rel, "reason": "missing file"})
            continue
        if not row.get("source"):
            report["rejected"].append({"file": rel, "reason": "no source"})
            continue
        data = _normalized(src)
        sha = hashlib.sha256(data).hexdigest()
        if sha in known:
            report["duplicates"].append(rel)
            continue
        target = corpus / _safe(str(row.get("domain") or "misc")) / f"{sha[:12]}-{_safe(src.name)}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        text = data.decode("utf-8", errors="ignore") if src.suffix.lower() in TEXT_SUFFIXES else ""
        hits = {kind: len(p.findall(text)) for kind, p in PII.items() if p.search(text)}
        if hits:
            report["pii"][target.relative_to(corpus).as_posix()] = hits
        _append(corpus, {"path": target.relative_to(corpus).as_posix(), "sha256": sha, "source": row["source"],
                         "domain": row.get("domain"), "material_type": row.get("material_type"),
                         "license": row.get("license"), "direction_id": row.get("direction_id"),
                         "added_at": time.time()})
        known.add(sha)
        report["added"].append(target.relative_to(corpus).as_posix())
    return report


def quarantine_dir(corpus: Path) -> Path:
    """Outside the corpus, so build (which gets the whole corpus dir) never sees flagged files."""
    return corpus.parent / f"{corpus.name}.quarantine"


def quarantine(corpus: Path) -> dict:
    record = corpus / LEAKAGE
    if not record.is_file():
        raise SystemExit("run `trajevo leakage --config <cfg> --corpus <corpus>` first")
    flagged = json.loads(record.read_text(encoding="utf-8")).get("flagged", [])
    moved = []
    for rel in flagged:
        src = corpus / rel
        if not src.exists():
            continue
        target = quarantine_dir(corpus) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
        _append(corpus, {"path": rel, "quarantined": True, "at": time.time()})
        moved.append(rel)
    return {"quarantined": moved}


def find(corpus: Path, domain: str | None, material_type: str | None, direction: str | None) -> list[dict]:
    rows = _rows(corpus)
    gone = {r["path"] for r in rows if r.get("quarantined")}
    out = []
    for row in rows:
        if row.get("quarantined") or row["path"] in gone or not (corpus / row["path"]).exists():
            continue
        if domain and domain not in str(row.get("domain") or ""):
            continue
        if material_type and material_type not in str(row.get("material_type") or ""):
            continue
        if direction and direction != row.get("direction_id"):
            continue
        out.append(row)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("add")
    p.add_argument("batch")
    p.add_argument("corpus")
    p = sub.add_parser("quarantine")
    p.add_argument("corpus")
    p = sub.add_parser("find")
    p.add_argument("corpus")
    p.add_argument("--domain")
    p.add_argument("--type", dest="material_type")
    p.add_argument("--direction")
    args = parser.parse_args(argv)
    if args.cmd == "add":
        result: object = add(Path(args.batch), Path(args.corpus))
    elif args.cmd == "quarantine":
        result = quarantine(Path(args.corpus))
    else:
        result = find(Path(args.corpus), args.domain, args.material_type, args.direction)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
