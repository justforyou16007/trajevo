"""env-adapt helper: verify the generation side holds no local-only material.

    python check_generation_side.py <root> [--secret-env NAME ...] [--local-run-root DIR]

Fails (exit 1) if <root> contains files named like local-only material (rubric, user_sim,
grades, outcomes, leakage records, directions, selection, difficulty, sim logs, dialogues),
any file containing the value of one of the given secret environment variables (scanned in
chunks, any size), or — with --local-run-root — any file byte-identical to a rubric.json or
user_sim.md under the local run root (catches renamed copies).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

FORBIDDEN = {"rubric.json", "user_sim.md", "grade.json", "outcome.json", "leakage.json", "directions.json",
             "selection.json", "difficulty.json", "sim.jsonl", "dialogue.jsonl"}
CHUNK = 1024 * 1024


def _contains(path: Path, needles: list[bytes]) -> bool:
    keep = max((len(n) for n in needles), default=1) - 1
    tail = b""
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            window = tail + chunk
            if any(n in window for n in needles):
                return True
            tail = window[-keep:] if keep else b""
    return False


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    parser.add_argument("--secret-env", action="append", default=[])
    parser.add_argument("--local-run-root")
    args = parser.parse_args()
    secrets = [os.environ[n].encode() for n in args.secret_env if os.environ.get(n)]
    local_hashes = set()
    if args.local_run_root:
        for name in ("rubric.json", "user_sim.md"):
            local_hashes.update(_sha(p) for p in Path(args.local_run_root).rglob(name) if p.is_file())
    problems = []
    for path in Path(args.root).rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if path.name in FORBIDDEN:
            problems.append(f"local-only file on the generation side: {path}")
        if secrets and _contains(path, secrets):
            problems.append(f"secret value found in {path}")
        if local_hashes and _sha(path) in local_hashes:
            problems.append(f"copy of a local rubric/user_sim on the generation side: {path}")
    for line in problems:
        print(line)
    print("ok" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
