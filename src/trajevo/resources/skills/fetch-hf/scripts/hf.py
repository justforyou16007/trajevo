"""Hugging Face Hub for material collection: search datasets, inspect one, list its files,
download a file (size-capped), read sample rows through the datasets server.

    python hf.py search "invoice ocr" [--limit 10]
    python hf.py info OWNER/DATASET
    python hf.py splits OWNER/DATASET
    python hf.py rows OWNER/DATASET [--config default] [--split train] [--offset 0] [--length 20]
    python hf.py download OWNER/DATASET PATH DEST [--revision main] [--max-bytes 20000000]

Prints JSON. HF_TOKEN (optional) for gated datasets; HTTPS_PROXY is honoured.
HF_ENDPOINT / HF_DATASETS_SERVER override the endpoints.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

HUB = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
SERVER = os.environ.get("HF_DATASETS_SERVER", "https://datasets-server.huggingface.co").rstrip("/")
MAX_BYTES = 20 * 1024 * 1024


def _request(url: str) -> urllib.request.Request:
    headers = {"User-Agent": "trajevo-fetch-hf"}
    token = os.environ.get("HF_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def get_json(url: str) -> Any:
    with urllib.request.urlopen(_request(url), timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def search(query: str, limit: int) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"search": query, "limit": str(limit), "full": "false"})
    return [{"id": d["id"], "downloads": d.get("downloads"), "likes": d.get("likes"),
             "tags": [t for t in d.get("tags", []) if t.startswith(("license:", "language:", "task_categories:",
                                                                     "size_categories:"))],
             "last_modified": d.get("lastModified")}
            for d in get_json(f"{HUB}/api/datasets?{params}")]


def info(repo: str) -> dict[str, Any]:
    data = get_json(f"{HUB}/api/datasets/{repo}")
    card = data.get("cardData") or {}
    return {"id": data.get("id"), "license": card.get("license"), "gated": data.get("gated"),
            "tags": data.get("tags", []), "downloads": data.get("downloads"),
            "files": [s["rfilename"] for s in data.get("siblings", [])]}


def splits(repo: str) -> Any:
    return get_json(f"{SERVER}/splits?{urllib.parse.urlencode({'dataset': repo})}").get("splits", [])


def rows(repo: str, config: str, split: str, offset: int, length: int) -> dict[str, Any]:
    params = urllib.parse.urlencode({"dataset": repo, "config": config, "split": split,
                                     "offset": str(offset), "length": str(min(length, 100))})
    data = get_json(f"{SERVER}/rows?{params}")
    return {"features": [f.get("name") for f in data.get("features", [])],
            "rows": [r.get("row") for r in data.get("rows", [])], "num_rows_total": data.get("num_rows_total")}


def download(repo: str, path: str, dest: Path, revision: str, max_bytes: int) -> dict[str, Any]:
    url = f"{HUB}/datasets/{repo}/resolve/{urllib.parse.quote(revision)}/{urllib.parse.quote(path)}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with urllib.request.urlopen(_request(url), timeout=300) as resp:
        size = int(resp.headers.get("Content-Length") or 0)
        if size > max_bytes:
            raise SystemExit(f"{path} has {size} bytes, more than --max-bytes {max_bytes}: take rows instead")
        with dest.open("wb") as fh:
            while chunk := resp.read(1 << 16):
                total += len(chunk)
                if total > max_bytes:
                    fh.close()
                    dest.unlink(missing_ok=True)
                    raise SystemExit(f"{path} is larger than --max-bytes {max_bytes}: take rows instead")
                fh.write(chunk)
    return {"url": url, "dest": str(dest), "bytes": total}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    for name in ("info", "splits"):
        sub.add_parser(name).add_argument("repo")
    p = sub.add_parser("rows")
    p.add_argument("repo")
    p.add_argument("--config", default="default")
    p.add_argument("--split", default="train")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--length", type=int, default=20)
    p = sub.add_parser("download")
    p.add_argument("repo")
    p.add_argument("path")
    p.add_argument("dest", type=Path)
    p.add_argument("--revision", default="main")
    p.add_argument("--max-bytes", type=int, default=MAX_BYTES)
    args = parser.parse_args(argv)
    if args.cmd == "search":
        out: Any = search(args.query, args.limit)
    elif args.cmd == "info":
        out = info(args.repo)
    elif args.cmd == "splits":
        out = splits(args.repo)
    elif args.cmd == "rows":
        out = rows(args.repo, args.config, args.split, args.offset, args.length)
    else:
        out = download(args.repo, args.path, args.dest, args.revision, args.max_bytes)
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
