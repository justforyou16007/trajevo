#!/usr/bin/env python3
"""Compile-only probe with key-error distillation, for the solver working inside a sandbox.

Why this exists
---------------
A full evaluation costs minutes and carries a long log tail. A build costs seconds. Iterating against
the compiler before paying for an evaluation is the single cheapest thing a solver can do, and the
feedback it needs is not the whole `make` output: it is the one to six distinct diagnostics, each as
`file:line: message`, with make's dependency-graph chatter and duplicate aic/aiv object builds removed.

This is the pilot's compile-probe loop reduced to the part that transfers: the probe itself. The
pilot drove it from the host because its model had no terminal; here the solver has one, so it drives
it — same feedback, no host round trip, and the repair stays in the solver's own context.

Usage (from inside the sandbox, with the operator's `kernel/` beside you):

    python3 build_probe.py [--dir <op_dir>] [--keep-build] [--json]

Exit codes: 0 the extension built and loaded, 1 it did not, 2 the probe could not run at all.
The last line of stdout is always `BUILD_PROBE: OK|FAIL|ERROR` so a caller can read the verdict
without parsing the log.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_errors import extract_key_errors, render_key_errors  # noqa: E402

TAIL = 8000  # how much raw log the failure path keeps for the caller


def _run(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return 124, (out + err) + f"\n(probe timed out after {timeout:.0f}s)"
    except FileNotFoundError as exc:
        return 127, f"{exc}"
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _called_op_name(op_dir: Path) -> str:
    """The operator name the solver's wrapper calls, or "" when it cannot be determined.

    Reads `torch.ops.npu.<name>` out of `model_new_ascendc.py`, which is the one place that decides
    what the rest of the world calls this operator. Empty means "do not check": a probe that cannot
    tell what should be called must not fail a delivery over its own uncertainty.
    """
    wrapper = op_dir / "model_new_ascendc.py"
    if not wrapper.is_file():
        return ""
    found = re.findall(r"torch\.ops\.npu\.([A-Za-z_][A-Za-z0-9_]*)", wrapper.read_text(
        encoding="utf-8", errors="replace"))
    if not found:
        return ""
    # The name invoked, not one mentioned in a comment: prefer the first that is also called with
    # an opening parenthesis somewhere in the file.
    called = [n for n in found if re.search(rf"torch\.ops\.npu\.{re.escape(n)}\s*\(", wrapper.read_text(
        encoding="utf-8", errors="replace"))]
    return (called or found)[0]


def probe(op_dir: Path, keep_build: bool, timeout: float) -> dict:
    """Build the operator's kernel and load the extension. Returns a verdict dict."""
    kernel = op_dir / "kernel"
    report: dict = {"dir": str(op_dir), "stages": [], "ok": False, "stage": "", "log": "", "key_errors": ""}
    if not (kernel / "CMakeLists.txt").is_file():
        report.update(stage="cmake", log=f"no {kernel}/CMakeLists.txt to build")
        return report

    ascend = os.environ.get("ASCEND_HOME_PATH", "")
    build = kernel / "build"
    if build.exists() and not keep_build:
        shutil.rmtree(build, ignore_errors=True)
    build.mkdir(parents=True, exist_ok=True)

    cmake_argv = ["cmake", str(kernel)]
    if os.environ.get("ASCENDC_SOC_VERSION"):
        cmake_argv.append(f"-DSOC_VERSION={os.environ['ASCENDC_SOC_VERSION']}")
    if ascend:
        cmake_argv.append(f"-DASCEND_CANN_PACKAGE_PATH={ascend}")
    cmake_argv += ["-DCMAKE_BUILD_TYPE=Release"]

    for stage, argv, where in (
        ("cmake", cmake_argv, build),
        ("make", ["make", "-j4"], build),
    ):
        code, out = _run(argv, where, timeout)
        report["stages"].append({"stage": stage, "rc": code})
        if code != 0:
            report.update(stage=stage, log=out[-TAIL:])
            report["key_errors"] = render_key_errors(extract_key_errors(out))
            return report

    # A built .so is not a working delivery: the extension has to load, which is where a schema
    # mismatch or an undefined symbol shows up. This is the step that catches what `make` passes over.
    libs = sorted(build.glob("*_ext*.so")) or sorted(build.glob("*.so"))
    if not libs:
        report.update(stage="load", log=f"no .so produced under {build}")
        return report

    # Loading is not enough: a library whose registered name differs from the one `model_new_*
    # .py` calls loads cleanly and only fails when something is actually invoked. So the probe
    # resolves the callable too, by the name the solver's own wrapper module calls.
    called = _called_op_name(op_dir)
    import_script = (
        "import glob, os, sys, torch\n"
        f"libs = sorted(glob.glob(os.path.join({str(build)!r}, '*.so')))\n"
        "if not libs:\n"
        "    print('no .so to load'); sys.exit(1)\n"
        "torch.ops.load_library(libs[0])\n"
        "print('loaded', os.path.basename(libs[0]))\n"
        f"called = {called!r}\n"
        "if called:\n"
        "    try:\n"
        "        getattr(torch.ops.npu, called)\n"
        "    except AttributeError:\n"
        "        print(f'the library registered no operator named {called!r}; the wrapper would fail "
        "at call time with \"no attribute {called}\"'); sys.exit(1)\n"
        "    print('operator resolvable: torch.ops.npu.' + called)\n"
    )
    env = {**os.environ}
    torch_lib = _run([sys.executable, "-c",
                      "import torch,os;print(os.path.join(os.path.dirname(torch.__file__),'lib'))"],
                     op_dir, 120)
    if torch_lib[0] == 0 and torch_lib[1].strip():
        env["LD_LIBRARY_PATH"] = (torch_lib[1].strip() + ":" + env.get("LD_LIBRARY_PATH", "")).rstrip(":")
    code, out = _run([sys.executable, "-c", import_script], op_dir, timeout)
    report["stages"].append({"stage": "load", "rc": code})
    if code != 0:
        report.update(stage="load", log=out[-TAIL:])
        report["key_errors"] = render_key_errors(extract_key_errors(out)) or out[-600:]
        return report

    report.update(ok=True, stage="ok")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", default=".", help="operator directory holding kernel/ (default: .)")
    parser.add_argument("--keep-build", action="store_true", help="reuse kernel/build instead of a clean build")
    parser.add_argument("--json", action="store_true", help="print the verdict as JSON")
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds per stage (default 1800)")
    args = parser.parse_args()

    op_dir = Path(args.dir).expanduser().resolve()
    if not op_dir.is_dir():
        print(f"not a directory: {op_dir}", file=sys.stderr)
        print("BUILD_PROBE: ERROR")
        return 2

    try:
        report = probe(op_dir, args.keep_build, args.timeout)
    except Exception as exc:  # the probe itself broke; say so instead of reporting a bad kernel
        print(f"probe could not run: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("BUILD_PROBE: ERROR")
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        if report["ok"]:
            print("the kernel builds and its extension loads")
        else:
            print(f"build failed at stage: {report['stage']}")
            if report["key_errors"]:
                print("\nkey errors (make chatter removed):")
                print(report["key_errors"])
            else:
                print("\nlast of the log:\n" + report["log"][-2000:])
    print(f"BUILD_PROBE: {'OK' if report['ok'] else 'FAIL'}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
