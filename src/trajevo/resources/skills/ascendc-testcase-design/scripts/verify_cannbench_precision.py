#!/usr/bin/env python3
"""Solver-side local verification, delegated to the verifier's `measure.py` and accuracy gate.

The old standalone self-test duplicated a subset of the verifier comparison, so solver runs could
diverge from final judgement (case generation, value-range materialisation, trial-2 anti-cache,
device/evidence checks, compile, speedup gate). This script now mirrors verifier `verify.py`:

    degradation -> accuracy pre-gate (verification_ascendc.py) -> compile -> measure.py

and locates the **same** `measure.py` / `cases.py` / `compare.py` and accuracy script used by the
verifier.

The only intended difference from verifier judging is the case scope: in the solver workspace this
script prefers `public_cases.json` (the public split), while the verifier reads
`prepared_cases.json` (the full public + private prepared suite). With the default
`private_case_ratio=0.0` both files contain the same rows.

Usage:
    python3 verify_cannbench_precision.py <task_dir> [--non-compute] [--cpu] [--two-trial]

`--two-trial` is accepted for backward compatibility; measure.py always performs the fresh-input
anti-cache probe on passing floating cases. JSON report is printed as the last stdout line.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys


def _find_measure(task_dir: Path) -> Path:
    candidates: list[Path] = []
    env_measure = os.environ.get("TRAJEVO_MEASURE", "").strip()
    if env_measure:
        candidates.append(Path(env_measure))
    here = Path(__file__).resolve().parent
    candidates.extend([
        here / "measure.py",
        task_dir / "eval" / "measure.py",
        task_dir.parent / "eval" / "measure.py",
        here.parents[2] / "kernel" / "measure.py" if len(here.parents) > 2 else Path("__missing__"),
    ])
    # Repo checkout used by unit tests: resources/skills/.../scripts -> resources/kernel/measure.py
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "kernel" / "measure.py")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    raise FileNotFoundError("measure.py not found beside this script, in <task_dir>/eval, or in the repo checkout")


def _load_measure(path: Path):
    spec = importlib.util.spec_from_file_location("trajevo_solver_measure", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot import measure.py from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["trajevo_solver_measure"] = module
    spec.loader.exec_module(module)
    return module


def _bench_settings(task_dir: Path) -> dict[str, str]:
    """Mirror verify.py's speedup.json -> TRAJEVO_* env mapping."""
    env: dict[str, str] = {}
    marker = task_dir / "speedup.json"
    if marker.is_file():
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        if isinstance(data, dict):
            if data.get("min_speedup") is not None:
                env["TRAJEVO_MIN_SPEEDUP"] = str(data["min_speedup"])
            if data.get("warmup") is not None:
                env["TRAJEVO_BENCH_WARMUP"] = str(data["warmup"])
            if data.get("iters") is not None:
                env["TRAJEVO_BENCH_ITERS"] = str(data["iters"])
    for key in ("TRAJEVO_MIN_SPEEDUP", "TRAJEVO_BENCH_WARMUP", "TRAJEVO_BENCH_ITERS"):
        if os.environ.get(key, "").strip():
            env[key] = os.environ[key].strip()
    return env


def _find_accuracy_script(task_dir: Path) -> Path | None:
    candidates: list[Path] = []
    env_script = os.environ.get("TRAJEVO_ACCURACY_SCRIPT", "").strip()
    if env_script:
        candidates.append(Path(env_script))
    here = Path(__file__).resolve().parent
    candidates.extend([
        task_dir / "eval" / "evaluate_accuracy.sh",
        here / "evaluate_accuracy.sh",
    ])
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "kernel" / "eval" / "evaluate_ascendc.sh")
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _accuracy_gate(task_dir: Path) -> tuple[bool | None, str, int]:
    """Run the same accuracy pre-gate verify.py runs before measure.py.

    Returns (passed, output, returncode). `passed is None` means the stage produced no readable
    `Result:` line — an infrastructure/configuration failure, not a kernel failure.
    """
    script = _find_accuracy_script(task_dir)
    if script is None:
        return None, "accuracy pre-gate script not found (evaluate_accuracy.sh / evaluate_ascendc.sh)", 2
    env = {**os.environ}
    env.setdefault("ASCENDC_SOC_VERSION", "Ascend910B2")
    env.setdefault("SOC_VERSION", env["ASCENDC_SOC_VERSION"])
    env.setdefault("ASCENDC_CLEAN_BUILD", "1")
    env.setdefault("PYTHONWARNINGS", "ignore")
    env["WORKDIR"] = str(task_dir)
    done = subprocess.run(
        ["bash", str(script), str(task_dir)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5400, env=env, cwd=str(task_dir),
    )
    output = (done.stdout or "") + (done.stderr or "")
    verdicts = [line.strip() for line in output.splitlines() if line.strip().startswith("Result:")]
    if not verdicts:
        return None, output, done.returncode
    passed = verdicts[-1].split(":", 1)[-1].strip().lower().startswith("pass")
    return passed, output, done.returncode


def _degraded(task_dir: Path, candidate: str = "model_new_ascendc.py") -> str | None:
    validator = task_dir / "eval" / "validate_ascendc_impl.py"
    if not validator.is_file():
        validator = Path(__file__).resolve().parent / "validate_ascendc_impl.py"
    if not validator.is_file():
        return f"degradation validator not found beside task or script: validate_ascendc_impl.py"
    candidate_path = task_dir / candidate
    if not candidate_path.is_file():
        return f"missing candidate file: {candidate}"
    done = subprocess.run([sys.executable, str(validator), str(candidate_path)],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=600)
    if done.returncode == 0:
        return None
    output = (done.stdout or "") + (done.stderr or "")
    return output.strip()[-2000:] or f"the degradation check refused it (exit {done.returncode})"


def _cases_file(task_dir: Path, explicit: str | None) -> str | None:
    if explicit:
        return explicit
    for name in ("public_cases.json", "prepared_cases.json"):
        if (task_dir / name).is_file():
            return name
    return None


def _operator_is_non_compute(task_dir: Path) -> bool:
    for marker in (task_dir / "eval" / "operator_type", task_dir / "type"):
        try:
            if marker.is_file() and marker.read_text(encoding="utf-8").strip() == "non_compute":
                return True
        except OSError:
            continue
    return False


def _has_kernel_sources(task_dir: Path) -> bool:
    kernel = task_dir / "kernel"
    if not kernel.is_dir():
        return False
    return any(path.is_file() for path in kernel.rglob("*"))


def _report_from_measure(result: dict, *, compiled: bool = True, build_log: str = "",
                         degraded: str | None = None, usable: bool | None = None) -> dict:
    failures: list[str] = []
    if degraded:
        failures.append(f"degradation check failed: {degraded}")
    if not compiled:
        failures.append("the kernel did not compile")
    for item in result.get("results", []) or []:
        if item.get("status") != "passed":
            why = item.get("why") or item.get("status")
            failures.append(f"case {item.get('case')} ({item.get('origin', 'default')}): {why}")
    if result.get("why") and str(result["why"]) not in " ".join(failures):
        failures.append(str(result["why"]))
    perf = result.get("performance")
    if isinstance(perf, dict) and not perf.get("passed", True) and perf.get("why"):
        if str(perf["why"]) not in " ".join(failures):
            failures.append(str(perf["why"]))
    passed = bool(result.get("passed")) and compiled and not degraded and usable is not False
    dropped = result.get("dropped", []) or []
    report = {
        "passed": passed,
        "correctness_passed": bool(result.get("correctness_passed", result.get("passed", False))) and compiled and not degraded,
        "compiled": bool(compiled),
        "trials": 2,  # compatibility field; measure.py integrates the fresh-input anti-cache probe
        "total_groups": result.get("cases", 0),
        "cases": result.get("cases", 0),
        "cases_ran": result.get("cases", 0),
        "proved": result.get("proved", 0),
        "failed": result.get("failed", 0) if isinstance(result.get("failed"), int) else len(failures),
        "dropped_count": len(dropped),
        "failed_count": result.get("failed", 0) if isinstance(result.get("failed"), int) else len(failures),
        "dropped": dropped,
        "failures": failures[:10],
        "results": result.get("results", []),
    }
    if not compiled:
        report["build_log"] = build_log[-4000:]
    if degraded:
        report["degraded"] = True
    if usable is False:
        report["usable"] = False
    if result.get("performance") is not None:
        report["performance"] = result.get("performance")
    if result.get("why"):
        report["why"] = result["why"]
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_dir", type=Path, help="Operator directory containing model.py & model_new_ascendc.py")
    parser.add_argument("--candidate", default="model_new_ascendc.py",
                        help="Candidate file inside task_dir (default: model_new_ascendc.py)")
    parser.add_argument("--non-compute", action="store_true",
                        help="Require bit-exact comparison across all dtypes")
    parser.add_argument("--two-trial", action="store_true",
                        help="Accepted for compatibility; measure.py always runs the fresh-input probe")
    parser.add_argument("--perturb", type=float, default=0.01,
                        help="Perturbation delta (measure.py uses 0.01, matching the verifier)")
    parser.add_argument("--cpu", action="store_true",
                        help="Allow CPU execution (for dry-run unit tests when NPU is absent)")
    parser.add_argument("--cases", default=None,
                        help="Case metadata file inside task_dir (default: public_cases.json, then prepared_cases.json)")
    args = parser.parse_args()

    task_dir = args.task_dir.resolve()
    if not task_dir.is_dir():
        print(json.dumps({"passed": False, "reason": f"task directory not found: {task_dir}",
                          "failures": [f"task directory not found: {task_dir}"], "results": []}))
        return 2
    if not (task_dir / "model.py").is_file() or not (task_dir / args.candidate).is_file():
        print(json.dumps({"passed": False, "reason": "missing model.py or candidate file",
                          "failures": ["missing model.py or candidate file"], "results": []}))
        return 1
    if args.cases and not (task_dir / args.cases).is_file():
        print(json.dumps({"passed": False, "usable": False,
                          "reason": f"case metadata file not found: {args.cases}",
                          "failures": [f"case metadata file not found: {args.cases}"],
                          "results": []}))
        return 2

    import torch as _torch
    if not args.cpu:
        npu = getattr(_torch, "npu", None)
        available = bool(getattr(npu, "is_available", lambda: False)()) if npu is not None else False
        if not available:
            print(json.dumps({"passed": False, "usable": False, "reason": "NPU device is not available",
                              "failures": ["NPU device is not available"], "results": []}))
            return 2

    os.environ["TRAJEVO_DEVICE"] = "cpu" if args.cpu else os.environ.get("TRAJEVO_DEVICE", "npu")
    if args.non_compute:
        os.environ["TRAJEVO_NON_COMPUTE"] = "1"
    env_settings = _bench_settings(task_dir)
    for key in ("TRAJEVO_MIN_SPEEDUP", "TRAJEVO_BENCH_WARMUP", "TRAJEVO_BENCH_ITERS"):
        if key not in env_settings and not os.environ.get(key, "").strip():
            os.environ.pop(key, None)
    for key, value in env_settings.items():
        os.environ[key] = value

    measure_path = _find_measure(task_dir)
    measure = _load_measure(measure_path)
    measure.CANDIDATE = args.candidate
    operator = (os.environ.get("TRAJEVO_OP") or task_dir.name).strip() or task_dir.name
    has_kernel = _has_kernel_sources(task_dir)

    # Mirror verifier verify.py: a delivery without kernel sources is a task failure, never a
    # torch-only pass. Unit tests in --cpu mode without a kernel directory keep the legacy dry-run.
    if not has_kernel and not args.cpu:
        report = _report_from_measure({}, degraded="the agent delivered no kernel sources")
        print(json.dumps(report, ensure_ascii=False))
        return 1
    if not has_kernel and args.cpu:
        degraded, compiled, build_log = None, True, "skipped (no kernel/ directory in --cpu mode)"
    else:
        degraded = _degraded(task_dir, args.candidate)
        if degraded:
            report = _report_from_measure({}, degraded=degraded)
            print(json.dumps(report, ensure_ascii=False))
            return 1
        if not args.cpu:
            accuracy_passed, accuracy_output, accuracy_rc = _accuracy_gate(task_dir)
            if accuracy_passed is None:
                report = _report_from_measure({
                    "passed": False,
                    "why": (f"the accuracy check said nothing readable (exit {accuracy_rc}): "
                            f"{accuracy_output.strip()[-800:]}"),
                    "cases": 0, "proved": 0, "failed": 0, "dropped": [], "results": [],
                }, usable=False)
                print(json.dumps(report, ensure_ascii=False))
                return 2
            if not accuracy_passed:
                report = _report_from_measure({
                    "passed": False,
                    "why": f"the benchmark's accuracy check refused it:\n{accuracy_output.strip()[-6000:]}",
                    "cases": 0, "proved": 0, "failed": 1, "dropped": [], "results": [],
                })
                report["accuracy_passed"] = False
                print(json.dumps(report, ensure_ascii=False))
                return 1
        compiled, build_log = measure.compile_kernel(task_dir, measure._detect_soc_version())
        if not compiled:
            report = _report_from_measure({}, compiled=False, build_log=build_log)
            print(json.dumps(report, ensure_ascii=False))
            return 1

    non_compute = (args.non_compute or os.environ.get("TRAJEVO_NON_COMPUTE", "") == "1"
                   or _operator_is_non_compute(task_dir))
    if non_compute:
        os.environ["TRAJEVO_NON_COMPUTE"] = "1"
    min_speedup = float(os.environ.get("TRAJEVO_MIN_SPEEDUP", "0") or 0)
    bench_warmup = max(int(os.environ.get("TRAJEVO_BENCH_WARMUP", "30") or 30), 1)
    bench_iters = max(int(os.environ.get("TRAJEVO_BENCH_ITERS", "5") or 5), 1)
    case_file = _cases_file(task_dir, args.cases)
    try:
        result = measure.judge(
            task_dir, operator, non_compute=non_compute, min_speedup=min_speedup,
            bench_warmup=bench_warmup, bench_iters=bench_iters, case_file=case_file,
        )
    except measure.Unusable as exc:
        report = _report_from_measure({"passed": False, "why": str(exc), "cases": 0, "proved": 0,
                                       "failed": 0, "dropped": [], "results": []}, usable=False)
        print(json.dumps(report, ensure_ascii=False))
        return 2
    except Exception as exc:
        report = _report_from_measure({"passed": False, "why": f"{type(exc).__name__}: {exc}",
                                       "cases": 0, "proved": 0, "failed": 0, "dropped": [], "results": []}, usable=False)
        print(json.dumps(report, ensure_ascii=False))
        return 2
    report = _report_from_measure(result, compiled=compiled, build_log=build_log)
    if not args.cpu:
        report["accuracy_passed"] = True
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
