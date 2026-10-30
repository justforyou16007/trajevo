#!/usr/bin/env python3
"""trajevo-env: the direction environment's only way to the hub (standard library only).

    trajevo-env status                 targets, every task's rounds and verdicts
    trajevo-env check TASK             every check of tasks/TASK (layout, format, task type,
                                       real files, MCP, leakage); nothing is run or kept
    trajevo-env calibrate TASK [--wait] [--timeout S]
                                       snapshot tasks/TASK and calibrate it: reference solution,
                                       untouched workspace, solver attempts; with --wait, block
                                       until the verdict and print where the report is
    trajevo-env wait JOB [--timeout S] block until a calibration job is done

TRAJEVO_ENV_URL, TRAJEVO_ENV_TOKEN and TRAJEVO_ENV_DIRECTION are set by the hub. Reports are
written to reports/<task>/r<round>.md in the working directory. Exit codes: 0 ok, 1 the check
or calibration said no, 2 usage or service error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def _call(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 600) -> dict[str, Any]:
    base = os.environ.get("TRAJEVO_ENV_URL", "").rstrip("/")
    token, direction = os.environ.get("TRAJEVO_ENV_TOKEN", ""), os.environ.get("TRAJEVO_ENV_DIRECTION", "")
    if not base or not token or not direction:
        raise SystemExit("trajevo-env: TRAJEVO_ENV_URL / TRAJEVO_ENV_TOKEN / TRAJEVO_ENV_DIRECTION are not set")
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{base}/d/{direction}/{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error")
        except (ValueError, OSError):
            detail = str(exc)
        print(json.dumps({"error": detail}, ensure_ascii=False, indent=1))
        raise SystemExit(2) from exc
    except (urllib.error.URLError, OSError) as exc:
        print(json.dumps({"error": f"the hub is not reachable: {exc}"}, ensure_ascii=False))
        raise SystemExit(2) from exc


def _print(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def _wait(job: str, timeout: float) -> int:
    deadline = time.monotonic() + timeout
    delay = 5.0
    while True:
        state = _call("GET", f"jobs/{job}", timeout=60)
        if state.get("state") != "running":
            _print(state)
            if state.get("state") == "done":
                print(f"\nreport: {state.get('report')}  (verdict {state.get('verdict')})")
                return 0 if state.get("verdict") == "accepted" else 1
            return 2
        if time.monotonic() > deadline:
            _print({**state, "note": f"still running after {timeout:.0f}s; run `trajevo-env wait {job}` later"})
            return 2
        time.sleep(delay)
        delay = min(delay * 1.5, 60.0)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # JSON with Chinese titles, whatever the locale (GBK on Windows)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="trajevo-env", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    p = sub.add_parser("check")
    p.add_argument("task")
    p = sub.add_parser("calibrate")
    p.add_argument("task")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=float, default=7200)
    p = sub.add_parser("wait")
    p.add_argument("job")
    p.add_argument("--timeout", type=float, default=7200)
    args = parser.parse_args(argv)
    if args.cmd == "status":
        _print(_call("GET", "status", timeout=60))
        return 0
    if args.cmd == "check":
        result = _call("POST", "check", {"task": args.task})
        _print(result)
        return 0 if result.get("ok") else 1
    if args.cmd == "calibrate":
        result = _call("POST", "calibrate", {"task": args.task})
        _print(result)
        if result.get("problems"):
            return 1
        return _wait(result["job"], args.timeout) if args.wait else 0
    return _wait(args.job, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
