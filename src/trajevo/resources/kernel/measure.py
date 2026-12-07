#!/usr/bin/env python3
"""Build the delivered kernel and judge it, one case at a time.

Runs in the verifier's environment, on the machine with the device. Four steps:

1. Compile the kernel from the sources the agent delivered and install the wheel.
2. Load the reference (`Model`) and the candidate (`ModelNew`), both on the NPU, both at the
   output's own dtype (synchronised with the upstream benchmark).
3. Materialise the operator's prepared test suite (`prepared_cases.json`), seeded deterministically
   from the operator name, and drop any case the reference itself cannot run (`cases.py`).
4. Judge each case in its own `try` block, applying `postprocess_output` when the reference model
   defines one, and checking that every returned tensor is materialised on the NPU.

A case proves something only if something finite in it was compared. An output with no elements
settles its shape and nothing else, so it is reported and not counted. A kernel every one of whose
cases proved nothing has not been shown to work.

Printed as JSON on the last line, for `verify.py` to read.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cases as case_builder  # noqa: E402
import compare as gate  # noqa: E402

REFERENCE = "model.py"
CANDIDATE = "model_new_ascendc.py"
PREPARED = "prepared_cases.json"
BUILD_TIMEOUT_S = float(os.environ.get("TRAJEVO_BUILD_TIMEOUT", "3600"))
# Origins that inject ±Inf/NaN or extreme dtype-boundary values; excluded from performance
# benchmarking so only normal finite cases are timed.
NON_NORMAL_ORIGINS = frozenset({"special_values", "type_boundary"})


class Unusable(Exception):
    """Judging could not happen. Nothing about the kernel follows from it."""


def run(argv: list[str], cwd: Path, timeout: float) -> tuple[int, str]:
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def compile_kernel(work: Path, soc: str, clean: bool = True) -> tuple[bool, str]:
    """Configure, build, package and install the delivered AscendC kernel project. A failure here
    is the kernel's — it did not compile — not ours."""
    kernel = work / "kernel"
    if not kernel.is_dir():
        return False, "no kernel/ directory was delivered"
    build = kernel / "build"
    if clean and build.exists():
        subprocess.run(["rm", "-rf", str(build)], check=False)
    build.mkdir(parents=True, exist_ok=True)
    home = os.environ.get("ASCEND_HOME_PATH", "")
    steps = [
        (["cmake", str(kernel), f"-DSOC_VERSION={soc}", f"-DASCEND_CANN_PACKAGE_PATH={home}",
          "-DCMAKE_BUILD_TYPE=Release"], build),
        (["make", f"-j{os.cpu_count() or 4}"], build),
        ([sys.executable, "setup.py", "bdist_wheel"], kernel),
    ]
    log = []
    for argv, where in steps:
        code, output = run(argv, where, BUILD_TIMEOUT_S)
        log.append(f"$ {' '.join(argv)}\n{output}")
        if code != 0:
            return False, "\n".join(log)[-6000:]
    wheels = sorted((kernel / "dist").glob("*.whl"))
    if not wheels:
        return False, "\n".join(log)[-4000:] + "\nthe build produced no wheel"
    code, output = run([sys.executable, "-m", "pip", "install", str(wheels[-1]), "--force-reinstall"],
                       kernel, BUILD_TIMEOUT_S)
    log.append(f"$ pip install {wheels[-1].name}\n{output}")
    return code == 0, "\n".join(log)[-6000:]


def load(path: Path, name: str, wanted: str):
    """The class a module defines, by name."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise Unusable(f"{path} cannot be imported")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    found = getattr(module, wanted, None)
    if found is None:
        raise Unusable(f"{path.name} defines no {wanted}")
    return module, found


def read_prepared(work: Path) -> list[dict] | None:
    """Read the prepared test suite entries (`prepared_cases.json`), or fall back to any `.json`
    case file in `work`."""
    prepared_file = work / PREPARED
    targets = [prepared_file] if prepared_file.is_file() else [
        c for c in sorted(work.glob("*.json"))
        if not c.name.endswith((".bak", "_all_case.json"))
    ]
    for candidate in targets:
        lines = []
        for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    return None
        if lines:
            return lines
    return None


def unmaterialised_reason(output, expected_device_type: str) -> str | None:
    """Refuse lazy/meta tensors or outputs left off the accelerator when the reference returned
    a tensor on the accelerator."""
    import torch

    for where, item in gate.flatten(output):
        if not isinstance(item, torch.Tensor):
            continue
        if getattr(item, "is_meta", False):
            return f"{where}: returned a meta tensor without materialised storage"
        if item.device.type != expected_device_type:
            return f"{where}: returned on device {item.device.type!r}, expected {expected_device_type!r}"
    return None


def _sync(device) -> None:
    import torch

    if getattr(device, "type", "") == "npu" and hasattr(torch, "npu"):
        torch.npu.synchronize()
    elif getattr(device, "type", "") == "cuda" and torch.cuda.is_available():
        torch.cuda.synchronize()


def _has_non_finite_tensor(value) -> bool:
    import torch

    if isinstance(value, torch.Tensor):
        return bool(value.is_floating_point() and value.numel() > 0 and not torch.isfinite(value).all())
    if isinstance(value, (list, tuple)):
        return any(_has_non_finite_tensor(item) for item in value)
    if isinstance(value, dict):
        return any(_has_non_finite_tensor(item) for item in value.values())
    return False


def _has_non_empty_tensor(value) -> bool:
    import torch

    if isinstance(value, torch.Tensor):
        return value.numel() > 0
    if isinstance(value, (list, tuple)):
        return any(_has_non_empty_tensor(item) for item in value)
    if isinstance(value, dict):
        return any(_has_non_empty_tensor(item) for item in value.values())
    return False


def _is_normal_bench_case(case) -> bool:
    if case.origin in NON_NORMAL_ORIGINS:
        return False
    if not _has_non_empty_tensor(case.inputs):
        return False
    return not _has_non_finite_tensor(case.inputs)


def _time_callable_ms(fn, make_inputs, device, warmup: int, iters: int) -> float:
    """Measure median execution time in milliseconds. Uses NPU/CUDA device events when available,
    falling back to perf_counter on CPU (for unit tests)."""
    import torch

    dev_type = getattr(device, "type", "")
    use_npu_events = dev_type == "npu" and hasattr(torch, "npu") and hasattr(torch.npu, "Event")
    use_cuda_events = dev_type == "cuda" and torch.cuda.is_available()

    with torch.no_grad():
        for _ in range(warmup):
            inp = make_inputs()
            fn(*inp)
        _sync(device)

        samples_ms: list[float] = []
        for _ in range(iters):
            inp = make_inputs()
            if use_npu_events:
                start = torch.npu.Event(enable_timing=True)
                end = torch.npu.Event(enable_timing=True)
                start.record()
                fn(*inp)
                end.record()
                torch.npu.synchronize()
                samples_ms.append(float(start.elapsed_time(end)))
            elif use_cuda_events:
                start = torch.cuda.Event(enable_timing=True)
                end = torch.cuda.Event(enable_timing=True)
                start.record()
                fn(*inp)
                end.record()
                torch.cuda.synchronize()
                samples_ms.append(float(start.elapsed_time(end)))
            else:
                t0 = time.perf_counter()
                fn(*inp)
                _sync(device)
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
    return max(float(statistics.median(samples_ms)), 1e-9)


def _compile_reference(ref_model, device):
    """Compile the reference model with `torch.compile`. Uses the NPU backend when running on NPU."""
    import torch

    if not hasattr(torch, "compile"):
        raise Unusable("torch.compile is unavailable in this PyTorch environment")
    if getattr(device, "type", "") == "npu":
        try:
            import torchair  # noqa: F401
            return torch.compile(ref_model, backend="npu")
        except Exception:
            return torch.compile(ref_model)
    return torch.compile(ref_model)


def benchmark_speedup(
    reference_class,
    candidate_class,
    cases: list,
    device,
    min_speedup: float,
    warmup: int,
    iters: int,
) -> dict:
    """Measure delivered AscendC kernel speedup over `torch.compile(Model)` across all normal
    cases. If `torch.compile` cannot produce a baseline on any normal case, raise `Unusable` so
    the verifier exits 2 (infrastructure / baseline unavailable) instead of blaming the solver."""
    normal_cases = [case for case in cases if _is_normal_bench_case(case)]
    if not normal_cases:
        raise Unusable("no normal finite cases available for torch.compile speedup benchmarking")

    shared_ref_compiled = None
    shared_cand = None
    case_timings: list[dict] = []
    ratios: list[float] = []
    baseline_errors: list[str] = []

    for case in normal_cases:
        base_inputs = case_builder.on(case_builder.clone(case.inputs), device)
        make_inputs = lambda src=base_inputs: case_builder.clone(src)  # noqa: E731

        try:
            if case.init_inputs:
                ref_model = reference_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                compiled_ref = _compile_reference(ref_model, device)
            else:
                if shared_ref_compiled is None:
                    shared_ref_compiled = _compile_reference(reference_class().to(device).eval(), device)
                compiled_ref = shared_ref_compiled
            compile_ms = _time_callable_ms(compiled_ref, make_inputs, device, warmup, iters)
        except Exception as exc:
            baseline_errors.append(f"case {case.index}: {type(exc).__name__}: {exc}")
            case_timings.append({
                "case": case.index, "origin": case.origin, "status": "baseline_failed",
                "why": f"torch.compile baseline failed ({type(exc).__name__}: {exc})",
            })
            continue

        try:
            if case.init_inputs:
                cand_model = candidate_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
            else:
                if shared_cand is None:
                    shared_cand = candidate_class().to(device).eval()
                cand_model = shared_cand
            candidate_ms = _time_callable_ms(cand_model, make_inputs, device, warmup, iters)
        except Exception as exc:
            return {
                "enabled": True,
                "baseline": "torch.compile",
                "threshold": min_speedup,
                "passed": False,
                "geomean_speedup": 0.0,
                "cases_timed": len(ratios),
                "cases_total": len(normal_cases),
                "cases": case_timings + [{
                    "case": case.index, "origin": case.origin, "status": "candidate_failed",
                    "why": f"candidate raised during timing ({type(exc).__name__}: {exc})",
                }],
                "why": f"candidate raised during benchmarking on case {case.index}: {type(exc).__name__}: {exc}",
            }

        speedup = compile_ms / candidate_ms
        ratios.append(speedup)
        case_timings.append({
            "case": case.index,
            "origin": case.origin,
            "status": "timed",
            "torch_compile_ms": round(compile_ms, 4),
            "candidate_ms": round(candidate_ms, 4),
            "speedup": round(speedup, 4),
        })

    if not ratios:
        detail = "; ".join(baseline_errors[:3]) or "unknown error"
        raise Unusable(f"torch.compile baseline unavailable on all {len(normal_cases)} normal cases: {detail}")

    geomean = math.exp(sum(math.log(max(r, 1e-9)) for r in ratios) / len(ratios))
    passed = geomean > min_speedup
    why = "" if passed else (
        f"geomean speedup over torch.compile is {geomean:.3f}x across {len(ratios)} normal cases "
        f"(required > {min_speedup:.3f}x)"
    )
    return {
        "enabled": True,
        "baseline": "torch.compile",
        "threshold": min_speedup,
        "passed": passed,
        "geomean_speedup": round(geomean, 4),
        "cases_timed": len(ratios),
        "cases_total": len(normal_cases),
        "baseline_skipped": len(baseline_errors),
        "cases": case_timings,
        "why": why,
    }


def judge(work: Path, operator: str, non_compute: bool = False,
          min_speedup: float = 0.0, bench_warmup: int = 5, bench_iters: int = 20) -> dict:
    """Load both models, materialise the prepared cases, and judge each one in its own `try`."""
    import torch

    device = torch.device(os.environ.get("TRAJEVO_DEVICE", "npu"))
    sys.path.insert(0, str(work))
    build_dir = work / "kernel" / "build"
    if build_dir.is_dir():
        sys.path.insert(0, str(build_dir))

    reference_module, reference_class = load(work / REFERENCE, "kernel_reference", "Model")
    candidate_module, candidate_class = load(work / CANDIDATE, "kernel_candidate", "ModelNew")

    # Seed PyTorch deterministically per operator before `get_input_groups()` runs so the base
    # tensors match across runs.
    torch.manual_seed(case_builder.seed_of(operator, -1))
    if hasattr(reference_module, "get_input_groups"):
        groups = reference_module.get_input_groups()
    elif hasattr(reference_module, "get_inputs"):
        single = reference_module.get_inputs()
        groups = [list(single) if isinstance(single, (list, tuple)) else [single]]
    else:
        raise Unusable(f"{REFERENCE} has neither get_input_groups() nor get_inputs()")
    if not isinstance(groups, list) or not groups:
        raise Unusable("get_input_groups() returned nothing to judge on")

    if hasattr(candidate_module, "get_init_inputs"):
        raw_init = candidate_module.get_init_inputs() or []
    elif hasattr(reference_module, "get_init_inputs"):
        raw_init = reference_module.get_init_inputs() or []
    else:
        raw_init = []

    prepared_entries = read_prepared(work)
    usable = case_builder.build(reference_class, groups, raw_init, prepared_entries, operator, device)
    if not usable.cases:
        raise Unusable("no case could be run by the reference itself: " + "; ".join(usable.dropped[:5]))

    shared_ref = None
    shared_cand = None
    results, failed, proved = [], 0, 0
    passed_cases = []

    for case in usable.cases:
        # Step 1: run reference in its own try — a reference failure on this case means the case
        # is unusable, not that the candidate failed.
        try:
            with torch.no_grad():
                if case.init_inputs:
                    ref_model = reference_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                else:
                    if shared_ref is None:
                        shared_ref = reference_class().to(device).eval()
                    ref_model = shared_ref
                ref_inputs = case_builder.on(case_builder.clone(case.inputs), device)
                expected = ref_model(*ref_inputs)
                if hasattr(ref_model, "postprocess_output"):
                    expected = ref_model.postprocess_output(expected, case.inputs)
        except Exception as exc:
            results.append({"case": case.index, "origin": case.origin, "status": "unusable",
                            "why": f"reference failed ({type(exc).__name__}: {exc})"})
            continue

        # Step 2: run candidate in its own try — an exception in `ModelNew` is a kernel failure on
        # this case, isolated so remaining cases still run.
        try:
            with torch.no_grad():
                if case.init_inputs:
                    cand_model = candidate_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                else:
                    if shared_cand is None:
                        shared_cand = candidate_class().to(device).eval()
                    cand_model = shared_cand
                cand_inputs = case_builder.on(case_builder.clone(case.inputs), device)
                got = cand_model(*cand_inputs)
                if hasattr(device, "type") and device.type == "npu" and hasattr(torch, "npu"):
                    torch.npu.synchronize()
                if hasattr(ref_model, "postprocess_output"):
                    got = ref_model.postprocess_output(got, case.inputs)
        except Exception as exc:
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True, "why": f"candidate raised {type(exc).__name__}: {exc}"})
            continue

        if bad_device := unmaterialised_reason(got, device.type):
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True, "why": bad_device})
            continue

        outcome = gate.compare(expected, got, non_compute=non_compute)
        if outcome.passed and outcome.evidence:
            proved += 1
        if outcome.passed:
            passed_cases.append(case)
        else:
            failed += 1
        results.append({"case": case.index, "origin": case.origin,
                        "status": "passed" if outcome.passed else "failed",
                        "evidence": outcome.evidence, "why": outcome.why})

    if proved == 0 and failed == 0:
        # Every case was empty or all-non-finite: nothing about the arithmetic was tested.
        return {"passed": False, "cases": len(usable.cases), "proved": 0, "failed": 0,
                "dropped": usable.dropped, "results": results,
                "why": f"0 of {len(usable.cases)} cases compared finite elements (empty or non-finite outputs only)"}

    correctness_passed = failed == 0 and proved > 0
    out: dict = {
        "passed": correctness_passed,
        "correctness_passed": correctness_passed,
        "cases": len(usable.cases),
        "proved": proved,
        "failed": failed,
        "dropped": usable.dropped,
        "results": results,
    }
    if correctness_passed and min_speedup > 0:
        perf = benchmark_speedup(
            reference_class, candidate_class, passed_cases, device,
            min_speedup=min_speedup, warmup=bench_warmup, iters=bench_iters,
        )
        out["performance"] = perf
        out["passed"] = bool(perf.get("passed"))
        if not out["passed"] and perf.get("why"):
            out["why"] = perf["why"]
    return out


def main() -> int:
    work = Path(os.environ.get("TRAJEVO_WORK_DIR") or (sys.argv[1] if len(sys.argv) > 1 else "."))
    operator = os.environ.get("TRAJEVO_OP", "operator")
    soc = os.environ.get("ASCENDC_SOC_VERSION", "Ascend910B3")
    non_compute = os.environ.get("TRAJEVO_NON_COMPUTE", "") == "1"
    min_speedup = float(os.environ.get("TRAJEVO_MIN_SPEEDUP", "0") or 0)
    bench_warmup = max(int(os.environ.get("TRAJEVO_BENCH_WARMUP", "5") or 5), 1)
    bench_iters = max(int(os.environ.get("TRAJEVO_BENCH_ITERS", "20") or 20), 1)
    report: dict = {"work": str(work), "operator": operator}
    if os.environ.get("TRAJEVO_SKIP_BUILD", "") == "1":
        built, log = True, "skipped build"
    else:
        built, log = compile_kernel(work, soc)
    report["compiled"] = built
    report["build_log"] = log
    if not built:
        report.update(passed=False, why="the kernel did not compile")
        print(json.dumps(report))
        return 0
    try:
        report.update(judge(
            work, operator, non_compute=non_compute,
            min_speedup=min_speedup, bench_warmup=bench_warmup, bench_iters=bench_iters,
        ))
    except Unusable as exc:
        report.update(usable=False, why=str(exc))
        print(json.dumps(report))
        return 2  # our problem, not the kernel's: the task is left unscored
    except Exception as exc:
        report.update(usable=False, why=f"{type(exc).__name__}: {exc}",
                      traceback=traceback.format_exc()[-4000:])
        print(json.dumps(report))
        return 2
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
