#!/usr/bin/env python3
"""Submit a task to the host coordinator from an isolated author workspace."""
import argparse
import json
from pathlib import Path
import time
import uuid

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("task", nargs="?", help="task directory relative to /workspace")
parser.add_argument("--user", action="store_true", help="enable Harbor's simulated user")
parser.add_argument("--persona", help="private persona file relative to the task directory")
parser.add_argument("--timeout", type=float, help="optional waiting deadline in seconds; default: unlimited")
parser.add_argument("--request-id", help="read the report of an existing submission without submitting again")
args = parser.parse_args()
root = Path("/workspace")
if not args.request_id:
    if not args.task:
        parser.error("provide a task directory or --request-id")
    task = (root / args.task).resolve()
    if not task.is_relative_to(root) or task == root or not task.is_dir():
        parser.error("task must be an existing directory within /workspace")
if args.timeout is not None and args.timeout <= 0:
    parser.error("--timeout must be positive")
if args.request_id and (len(args.request_id) != 32 or any(c not in "0123456789abcdef" for c in args.request_id)):
    parser.error("--request-id must be the 32-character ID printed on submission")
request_id = args.request_id or uuid.uuid4().hex
requests = root / ".trajevo/requests"
requests.mkdir(parents=True, exist_ok=True)
if not args.request_id:
    temporary = requests / f"{request_id}.tmp"
    temporary.write_text(json.dumps({"task": task.relative_to(root).as_posix(),
        "simulated_user": args.user, "persona": args.persona}), encoding="utf-8")
    temporary.replace(requests / f"{request_id}.json")
elif not (requests / f"{request_id}.json").is_file():
    parser.error("request does not exist in this workspace")
print(f"request_id={request_id}", flush=True)
report = root / ".trajevo/reports" / f"{request_id}.json"
deadline = time.monotonic() + args.timeout if args.timeout is not None else None
while deadline is None or time.monotonic() < deadline:
    if report.is_file():
        print(report.read_text(encoding="utf-8"))
        raise SystemExit(0)
    time.sleep(0.5)
raise SystemExit("still pending: host may be stopped; inspect the run or resume it")
