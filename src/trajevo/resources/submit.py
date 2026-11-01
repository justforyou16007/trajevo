#!/usr/bin/env python3
"""Submit a task to the host coordinator from an isolated author workspace."""
import argparse
import json
from pathlib import Path
import time
import uuid

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("task", help="task directory relative to /workspace")
parser.add_argument("--user", action="store_true", help="enable Harbor's simulated user")
parser.add_argument("--persona", help="private persona file relative to the task directory")
parser.add_argument("--timeout", type=float, default=3600)
args = parser.parse_args()
root = Path("/workspace")
task = (root / args.task).resolve()
if not task.is_relative_to(root) or task == root or not task.is_dir():
    parser.error("task must be an existing directory within /workspace")
request_id = uuid.uuid4().hex
requests = root / ".trajevo/requests"
requests.mkdir(parents=True, exist_ok=True)
temporary = requests / f"{request_id}.tmp"
temporary.write_text(json.dumps({"task": task.relative_to(root).as_posix(),
    "simulated_user": args.user, "persona": args.persona}), encoding="utf-8")
temporary.replace(requests / f"{request_id}.json")
report = root / ".trajevo/reports" / f"{request_id}.json"
deadline = time.monotonic() + args.timeout
while time.monotonic() < deadline:
    if report.is_file():
        print(report.read_text(encoding="utf-8"))
        raise SystemExit(0)
    time.sleep(0.5)
raise SystemExit("still pending: host may be stopped; inspect the run or resume it")
