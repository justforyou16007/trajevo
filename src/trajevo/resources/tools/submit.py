#!/usr/bin/env python3
"""Submit a task to the TrajEvo host from an author workspace.

Submitting returns at once with a request id; the evaluation report arrives later as a host
message (and as .trajevo/host/reports/<id>.json). `--status` tells the host this scene is done or
blocked, so it stops checking in.
"""
import argparse
import json
from pathlib import Path
import uuid

parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
parser.add_argument("task", nargs="?", help="task directory relative to /workspace")
parser.add_argument("--user", action="store_true", help="enable Harbor's simulated user")
parser.add_argument("--persona", help="private persona file relative to the task directory")
parser.add_argument("--request-id", help="print the report of an earlier submission without submitting again")
parser.add_argument("--status", choices=("done", "blocked", "working"), help="declare this scene done, blocked, or working again")
parser.add_argument("--note", default="", help="why the scene is done or blocked")
args = parser.parse_args()
root = Path("/workspace")
trajevo = root / ".trajevo"

if args.status:
    if args.task or args.request_id:
        parser.error("--status cannot be combined with a submission")
    temporary = trajevo / "status.json.tmp"
    trajevo.mkdir(exist_ok=True)
    temporary.write_text(json.dumps({"status": args.status, "note": " ".join(args.note.split())[:300]}), encoding="utf-8")
    temporary.replace(trajevo / "status.json")
    print(f"scene status: {args.status}")
    raise SystemExit(0)

if args.request_id:
    if len(args.request_id) != 32 or any(c not in "0123456789abcdef" for c in args.request_id):
        parser.error("--request-id must be the 32-character ID printed on submission")
    if not (trajevo / "requests" / f"{args.request_id}.json").is_file():
        parser.error("request does not exist in this workspace")
    report = trajevo / "host/reports" / f"{args.request_id}.json"
    if report.is_file():
        print(report.read_text(encoding="utf-8"))
    else:
        print("pending: the report will arrive as a host message")
    raise SystemExit(0)

if not args.task:
    parser.error("provide a task directory, --request-id or --status")
task = (root / args.task).resolve()
if not task.is_relative_to(root) or task == root or not task.is_dir():
    parser.error("task must be an existing directory within /workspace")
request_id = uuid.uuid4().hex
requests = trajevo / "requests"
requests.mkdir(parents=True, exist_ok=True)
temporary = requests / f"{request_id}.tmp"
temporary.write_text(json.dumps({"task": task.relative_to(root).as_posix(),
    "simulated_user": args.user, "persona": args.persona}), encoding="utf-8")
temporary.replace(requests / f"{request_id}.json")
print(f"request_id={request_id}\nSubmitted. The evaluation report will arrive as a host message; "
      "keep working or end your turn.", flush=True)
