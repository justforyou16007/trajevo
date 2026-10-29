"""GitHub for material collection: search repositories, list a tree, read issues, download a
file, shallow-clone a repository (agent instruction files removed). Standard library + git.

    python github.py search-repos "csv parser language:python" [--limit 10] [--sort stars]
    python github.py tree OWNER/REPO [--ref main]
    python github.py issues OWNER/REPO [--state closed] [--limit 20]
    python github.py file OWNER/REPO PATH DEST [--ref main]
    python github.py clone OWNER/REPO DEST [--ref TAG]

Prints JSON. GITHUB_TOKEN (optional) raises the rate limit; HTTPS_PROXY is honoured.
GITHUB_API_URL / GITHUB_RAW_URL / GITHUB_URL override the endpoints.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
RAW = os.environ.get("GITHUB_RAW_URL", "https://raw.githubusercontent.com").rstrip("/")
WEB = os.environ.get("GITHUB_URL", "https://github.com").rstrip("/")
MAX_BYTES = 20 * 1024 * 1024
HARNESS_FILES = {"claude.md", "claude.local.md", ".claude", ".mcp.json", "agents.md", ".codex"}


def _request(url: str, accept: str = "application/vnd.github+json") -> urllib.request.Request:
    headers = {"Accept": accept, "User-Agent": "trajevo-fetch-github"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith(API):
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def get_json(url: str) -> Any:
    with urllib.request.urlopen(_request(url), timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download(url: str, dest: Path, max_bytes: int = MAX_BYTES) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with urllib.request.urlopen(_request(url, "*/*"), timeout=120) as resp, dest.open("wb") as fh:
        while chunk := resp.read(1 << 16):
            total += len(chunk)
            if total > max_bytes:
                fh.close()
                dest.unlink(missing_ok=True)
                raise SystemExit(f"{url} is larger than {max_bytes} bytes")
            fh.write(chunk)
    return total


def search_repos(query: str, limit: int, sort: str | None) -> list[dict[str, Any]]:
    params = {"q": query, "per_page": str(min(limit, 100)), **({"sort": sort} if sort else {})}
    data = get_json(f"{API}/search/repositories?{urllib.parse.urlencode(params)}")
    return [{"repo": r["full_name"], "description": r.get("description"), "stars": r.get("stargazers_count"),
             "license": (r.get("license") or {}).get("spdx_id"), "language": r.get("language"),
             "default_branch": r.get("default_branch"), "url": r.get("html_url"), "pushed_at": r.get("pushed_at")}
            for r in data.get("items", [])[:limit]]


def tree(repo: str, ref: str) -> list[dict[str, Any]]:
    data = get_json(f"{API}/repos/{repo}/git/trees/{urllib.parse.quote(ref)}?recursive=1")
    return [{"path": t["path"], "type": t["type"], "size": t.get("size")} for t in data.get("tree", [])]


def issues(repo: str, state: str, limit: int) -> list[dict[str, Any]]:
    params = urllib.parse.urlencode({"state": state, "per_page": str(min(limit, 100))})
    data = get_json(f"{API}/repos/{repo}/issues?{params}")
    return [{"number": i["number"], "title": i["title"], "state": i["state"], "url": i.get("html_url"),
             "is_pr": "pull_request" in i, "body": (i.get("body") or "")[:4000]} for i in data[:limit]]


def _remove(path: Path) -> None:
    def writable(func: Any, p: str, _exc: Any) -> None:
        os.chmod(p, stat.S_IWRITE)
        func(p)

    if path.is_dir() and not path.is_symlink():
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=writable)  # read-only git objects on Windows
        else:  # pragma: no cover
            shutil.rmtree(path, onerror=writable)
    else:
        path.unlink(missing_ok=True)


def strip_harness_files(root: Path) -> list[str]:
    """Agent instruction / config files would steer whoever later works in this tree."""
    removed = []
    for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.name.casefold() in HARNESS_FILES and ".git" not in path.relative_to(root).parts:
            removed.append(path.relative_to(root).as_posix())
            _remove(path)
    return sorted(removed)


def clone(repo: str, dest: Path, ref: str | None) -> dict[str, Any]:
    if dest.exists():
        raise SystemExit(f"{dest} already exists")
    cmd = ["git", "clone", "--depth", "1", "--quiet", *(["--branch", ref] if ref else []), f"{WEB}/{repo}.git", str(dest)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    removed = strip_harness_files(dest)
    files = [p for p in dest.rglob("*") if p.is_file() and ".git" not in p.relative_to(dest).parts]
    return {"repo": repo, "dest": str(dest), "files": len(files), "bytes": sum(p.stat().st_size for p in files),
            "removed_harness_files": removed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("search-repos")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--sort", choices=["stars", "forks", "updated"])
    p = sub.add_parser("tree")
    p.add_argument("repo")
    p.add_argument("--ref", default="HEAD")
    p = sub.add_parser("issues")
    p.add_argument("repo")
    p.add_argument("--state", default="all", choices=["open", "closed", "all"])
    p.add_argument("--limit", type=int, default=20)
    p = sub.add_parser("file")
    p.add_argument("repo")
    p.add_argument("path")
    p.add_argument("dest", type=Path)
    p.add_argument("--ref", default="HEAD")
    p = sub.add_parser("clone")
    p.add_argument("repo")
    p.add_argument("dest", type=Path)
    p.add_argument("--ref")
    args = parser.parse_args(argv)
    if args.cmd == "search-repos":
        out: Any = search_repos(args.query, args.limit, args.sort)
    elif args.cmd == "tree":
        out = tree(args.repo, args.ref)
    elif args.cmd == "issues":
        out = issues(args.repo, args.state, args.limit)
    elif args.cmd == "file":
        url = f"{RAW}/{args.repo}/{urllib.parse.quote(args.ref)}/{urllib.parse.quote(args.path)}"
        out = {"url": url, "dest": str(args.dest), "bytes": download(url, args.dest)}
    else:
        out = clone(args.repo, args.dest, args.ref)
    sys.stdout.write(json.dumps(out, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
