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

import csv
import glob
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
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
# Non-compute task types emitted in msprof `task_time_*.csv` (aligned with vime-ascendc
# `msprof_perf_summary.py`).
_MSPROF_META_KERNEL_TYPES = frozenset({
    "PROFILING_ENABLE", "PROFILING_DISABLE", "TASK_TIMEOUT_SET", "EVENT_RECORD", "",
})


class Unusable(Exception):
    """Judging could not happen. Nothing about the kernel follows from it."""


def run(argv: list[str], cwd: Path, timeout: float, env: dict[str, str] | None = None) -> tuple[int, str]:
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
    return done.returncode, (done.stdout or "") + (done.stderr or "")


def _detect_soc_version() -> str:
    """Resolve the active NPU SoC version consistently across agent & verifier containers.

    Priority: explicit `ASCENDC_SOC_VERSION` -> container `SOC_VERSION` -> fallback `Ascend910B3`.
    """
    for key in ("ASCENDC_SOC_VERSION", "SOC_VERSION"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return "Ascend910B3"


def compile_kernel(work: Path, soc: str, clean: bool = True) -> tuple[bool, str]:
    """Configure, build, package and install the delivered AscendC kernel project. A failure here
    is the kernel's — it did not compile — not ours.

    Both `kernel/build/<sym>_ext*.so` (direct `torch.ops.load_library` path) and the installed
    wheel (`setup.py bdist_wheel` + `pip install`) are built deterministically in Release mode.
    """
    kernel = work / "kernel"
    if not kernel.is_dir():
        return False, "no kernel/ directory was delivered"
    build = kernel / "build"
    dist = kernel / "dist"
    if clean:
        for stale in (build, dist):
            if stale.exists():
                shutil.rmtree(stale, ignore_errors=True)
    build.mkdir(parents=True, exist_ok=True)
    home = os.environ.get("ASCEND_HOME_PATH", "")
    build_env = {**os.environ, "SOC_VERSION": soc, "ASCENDC_SOC_VERSION": soc}
    if home:
        build_env["ASCEND_HOME_PATH"] = home
    steps = [
        (["cmake", str(kernel), f"-DSOC_VERSION={soc}", f"-DASCEND_CANN_PACKAGE_PATH={home}",
          "-DCMAKE_BUILD_TYPE=Release"], build),
        (["make", f"-j{os.cpu_count() or 4}"], build),
        ([sys.executable, "setup.py", "bdist_wheel"], kernel),
    ]
    log = []
    for argv, where in steps:
        code, output = run(argv, where, BUILD_TIMEOUT_S, env=build_env)
        log.append(f"$ {' '.join(argv)}\n{output}")
        if code != 0:
            return False, "\n".join(log)[-6000:]
    built_sos = sorted(build.glob("*.so"))
    if not built_sos:
        return False, "\n".join(log)[-4000:] + "\nthe build produced no shared library (.so) in kernel/build/"
    wheels = sorted(dist.glob("*.whl"))
    if not wheels:
        return False, "\n".join(log)[-4000:] + "\nthe build produced no wheel"
    code, output = run(
        [sys.executable, "-m", "pip", "install", str(wheels[-1]), "--force-reinstall", "--no-deps"],
        kernel,
        BUILD_TIMEOUT_S,
        env=build_env,
    )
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


def read_prepared(work: Path, case_file: str | None = None) -> list[dict] | None:
    """Read the test-suite entries (`prepared_cases.json` by default, or `case_file`), falling
    back to any `.json` case file in `work`."""
    named = case_file or PREPARED
    preferred = work / named
    targets = [preferred] if preferred.is_file() else [
        c for c in sorted(work.glob("*.json"))
        if not c.name.endswith((".bak", "_all_case.json"))
    ]
    for candidate in targets:
        lines = []
        parsed = True
        for line in candidate.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    lines.append(json.loads(line))
                except ValueError:
                    parsed = False
                    break
        if parsed and lines:
            return lines
    return None


def unmaterialised_reason(output, expected_device_type: str, reference=None) -> str | None:
    """Refuse lazy/meta tensors or outputs whose device does not match the reference contract.

    Normally the reference output lives on the accelerator and so must the candidate output.  A
    few imported references intentionally return a CPU tensor for some output (e.g. post-processing
    done on CPU in `model.py`); in that case the candidate is expected to follow the reference
    output's device for that output rather than being rejected for matching it.
    """
    import torch

    expected_map = dict(gate.flatten(reference)) if reference is not None else {}
    for where, item in gate.flatten(output):
        if not isinstance(item, torch.Tensor):
            continue
        if getattr(item, "is_meta", False):
            return f"{where}: returned a meta tensor without materialised storage"
        allowed = expected_device_type
        expected_item = expected_map.get(where)
        if isinstance(expected_item, torch.Tensor):
            expected_type = getattr(getattr(expected_item, "device", None), "type", None)
            if expected_type and expected_type != expected_device_type:
                allowed = expected_type
        if item.device.type != allowed:
            return f"{where}: returned on device {item.device.type!r}, expected {allowed!r}"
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


def _grad_enabled(fn):
    """Wrap `fn` so it runs with autograd enabled even inside `_time_callable_ms`'s `no_grad`.

    `torch.compile` references of gradient operators compute their result through
    `backward()`/`autograd.grad()` inside `forward()` and fail without grad."""
    def call(*args, **kwargs):
        with torch.enable_grad():
            return fn(*args, **kwargs)
    return call


def _time_callable_ms(fn, inputs_pool: list, device, warmup: int, iters: int) -> float:
    """Measure median execution time in milliseconds using a pre-allocated input clone pool
    (CANN Bench v2 S1 + P1): no `.clone()` happens inside the timed window, and each iteration
    rotates across distinct memory addresses (`data_ptr()`) to prevent pointer-keyed caching."""
    import torch

    dev_type = getattr(device, "type", "")
    use_npu_events = dev_type == "npu" and hasattr(torch, "npu") and hasattr(torch.npu, "Event")
    use_cuda_events = dev_type == "cuda" and torch.cuda.is_available()
    pool_len = max(len(inputs_pool), 1)

    with torch.no_grad():
        for idx in range(warmup):
            fn(*inputs_pool[idx % pool_len])
        _sync(device)

        samples_ms: list[float] = []
        for idx in range(iters):
            inp = inputs_pool[(warmup + idx) % pool_len]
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


def _collect_task_time_kernels(rows: list[dict]) -> list[tuple[float, str, float]]:
    """Collect positive non-metadata device tasks ordered by `task_start(us)`, aligned with
    vime-ascendc's `msprof_perf_summary.py`."""
    kernels: list[tuple[float, str, float]] = []
    for row in rows:
        if row.get("kernel_type", "") in _MSPROF_META_KERNEL_TYPES:
            continue
        try:
            duration = float(row.get("task_time(us)", "") or 0)
            start = float((row.get("task_start(us)", "") or "0").strip())
        except ValueError:
            continue
        if duration > 0:
            kernels.append((start, row.get("kernel_name", "unknown"), duration))
    kernels.sort(key=lambda item: item[0])
    return kernels


def _parse_grouped_msprof_csv(
    prof_dir: str | Path,
    manifest_path: Path,
    repeats: int,
) -> tuple[dict[tuple[int, str], dict] | None, str | None]:
    """Split a single grouped `msprof --task-time=on --ascendcl=on` `task_time_*.csv` back into
    per-(case, impl) median durations using per-iteration paired `EVENT_RECORD` markers (CANN
    Bench v2 P1 + vime-ascendc grouped engine).

    Supports both:
    - per-iteration marker pairs (`marker_pairs == repeats`, each pair yields one iteration's
      device task sum, aggregated with `statistics.median` so outliers do not skew speedup);
    - legacy single-pair blocks (`marker_pairs == 1`, total divided by `repeats`).
    """
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        blocks = payload.get("blocks")
        if not isinstance(blocks, list):
            return None, "invalid grouped manifest: missing blocks list"
    except Exception as exc:
        return None, f"invalid grouped manifest: {exc}"

    csv_files = sorted(glob.glob(os.path.join(str(prof_dir), "mindstudio_profiler_output", "task_time_*.csv")))
    if not csv_files:
        return None, "no task_time csv found"
    try:
        with open(csv_files[0], "r", encoding="utf-8", errors="replace") as stream:
            rows = list(csv.DictReader(stream))
        rows.sort(key=lambda row: float((row.get("task_start(us)", "") or "0").strip() or 0.0))
    except Exception as exc:
        return None, f"read task_time csv error: {exc}"

    def _pair_count(block: dict) -> int:
        if "marker_pairs" in block:
            return max(0, int(block["marker_pairs"]))
        return 1 if block.get("has_markers") else 0

    expected = sum(2 * _pair_count(block) for block in blocks)
    marker_positions = [idx for idx, row in enumerate(rows) if row.get("kernel_type") == "EVENT_RECORD"]
    if len(marker_positions) != expected:
        return None, f"grouped marker mismatch: expected {expected}, found {len(marker_positions)}"

    measurements: dict[tuple[int, str], dict] = {}
    marker_idx = 0
    for block in blocks:
        key = (int(block["case"]), str(block["impl"]))
        pairs = _pair_count(block)
        if pairs == 0:
            measurements[key] = {"duration_us": None, "npu_tasks": 0, "error": block.get("error")}
            continue
        iter_durations: list[float] = []
        total_tasks = 0
        for _ in range(pairs):
            start_pos = marker_positions[marker_idx]
            end_pos = marker_positions[marker_idx + 1]
            marker_idx += 2
            if end_pos <= start_pos:
                return None, f"invalid grouped marker order for case {key[0]} {key[1]}"
            kernels = _collect_task_time_kernels(rows[start_pos + 1:end_pos])
            total_tasks += len(kernels)
            if kernels:
                iter_durations.append(sum(item[2] for item in kernels))
        if block.get("ok") and iter_durations:
            if pairs == 1 and repeats > 1:
                duration_us = iter_durations[0] / max(1, repeats)
            else:
                duration_us = float(statistics.median(iter_durations))
            measurements[key] = {
                "duration_us": duration_us,
                "npu_tasks": total_tasks,
                "samples_us": [round(d, 4) for d in iter_durations],
                "error": None,
            }
        else:
            measurements[key] = {
                "duration_us": None,
                "npu_tasks": total_tasks,
                "error": block.get("error") or "zeroed_by_no_npu_perf: no timed NPU device task found",
            }
    return measurements, None


def _build_grouped_msprof_wrapper(
    work: Path,
    block_specs: list[dict],
    manifest_path: Path,
    warmup: int,
    repeats: int,
    seed: int,
) -> str:
    """Generate a single Python/NPU script that runs every `(case, impl)` block serially inside
    one `msprof` invocation:

    - Pre-allocates an input clone pool OUTSIDE the timed window (`pool_size = max(repeats, 4)`)
      so `.clone()` never pollutes device timing AND every iteration rotates across distinct
      device memory addresses (`data_ptr()`), defeating pointer-keyed caching (CANN Bench v2 S1 + P1).
    - Captures references to original `torch.npu.Event` / `torch.npu.synchronize` before importing
      the candidate module and verifies they were not monkey-patched (CANN Bench v2 S2).
    - Brackets each timed iteration with its own `EVENT_RECORD` pair so the parser takes the
      median across `repeats` iterations, and synchronizes before profiler teardown.
    """
    return f"""\
#!/usr/bin/env python3
import importlib.util
import json
import sys
import torch
from pathlib import Path

work = Path({str(work)!r})
manifest_path = Path({str(manifest_path)!r})
blocks = {block_specs!r}
warmup = {max(0, int(warmup))}
repeats = {max(1, int(repeats))}
seed = {int(seed)}

sys.path.insert(0, str(work / "kernel" / "build"))
sys.path.insert(0, str(work))

# Pin real NPU timing/sync callables before candidate code executes (CANN Bench v2 S2).
_REAL_EVENT = torch.npu.Event
_REAL_SYNC = torch.npu.synchronize

def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

def _clone(value):
    if isinstance(value, torch.Tensor):
        return value.clone()
    if isinstance(value, list):
        return [_clone(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_clone(v) for v in value)
    if isinstance(value, dict):
        return {{k: _clone(v) for k, v in value.items()}}
    return value

def _move(value, device):
    if isinstance(value, torch.Tensor):
        return value.to(device)
    if isinstance(value, list):
        return [_move(v, device) for v in value]
    if isinstance(value, tuple):
        return tuple(_move(v, device) for v in value)
    if isinstance(value, dict):
        return {{k: _move(v, device) for k, v in value.items()}}
    return value

def _compile_ref(model):
    if not hasattr(torch, "compile"):
        raise RuntimeError("torch.compile is unavailable")
    try:
        import torchair  # noqa: F401
        return torch.compile(model, backend="npu")
    except Exception:
        return torch.compile(model)

device = torch.device("npu")
ref_mod = _load(work / {REFERENCE!r}, "grouped_ref_mod")
cand_mod = _load(work / {CANDIDATE!r}, "grouped_cand_mod")
if torch.npu.Event is not _REAL_EVENT or torch.npu.synchronize is not _REAL_SYNC:
    raise RuntimeError("anti_cheat: candidate monkey-patched torch.npu timing/sync API")
ref_cls = getattr(ref_mod, "Model")
cand_cls = getattr(cand_mod, "ModelNew")

shared_ref = None
shared_cand = None
results = []

def _save():
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    tmp.write_text(json.dumps({{"blocks": results}}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(manifest_path)

for block in blocks:
    entry = {{
        "case": block["case"], "impl": block["impl"],
        "ok": False, "has_markers": False, "marker_pairs": 0, "error": None,
    }}
    try:
        torch.manual_seed(seed)
        try:
            torch.npu.manual_seed_all(seed)
        except Exception:
            pass
        payload = torch.load(block["case_path"], map_location="cpu")
        base_dev = _move(payload["inputs"], device)
        # Pre-allocate distinct-address input clone pool OUTSIDE timed markers (S1 + P1).
        pool_size = max(repeats, 4)
        inputs_pool = [base_dev] + [_clone(base_dev) for _ in range(pool_size - 1)]
        _REAL_SYNC()

        init_inputs = payload.get("init_inputs") or []
        if block["impl"] == "reference":
            if init_inputs:
                model = _compile_ref(ref_cls(*_move(_clone(init_inputs), device)).to(device).eval())
            else:
                if shared_ref is None:
                    shared_ref = _compile_ref(ref_cls().to(device).eval())
                model = shared_ref
        else:
            if init_inputs:
                model = cand_cls(*_move(_clone(init_inputs), device)).to(device).eval()
            else:
                if shared_cand is None:
                    shared_cand = cand_cls().to(device).eval()
                model = shared_cand

        _grad_context = torch.enable_grad if block["impl"] == "reference" else torch.no_grad

        for w_idx in range(warmup):
            with _grad_context():
                model(*inputs_pool[w_idx % pool_size])
            _REAL_SYNC()

        timed_err = None
        for r_idx in range(repeats):
            start_ev = _REAL_EVENT()
            end_ev = _REAL_EVENT()
            start_ev.record()
            try:
                with _grad_context():
                    model(*inputs_pool[(warmup + r_idx) % pool_size])
            except Exception as exc:
                timed_err = exc
            finally:
                end_ev.record()
                end_ev.synchronize()
                entry["marker_pairs"] += 1
                entry["has_markers"] = True
            if timed_err is not None:
                break

        if torch.npu.Event is not _REAL_EVENT or torch.npu.synchronize is not _REAL_SYNC:
            raise RuntimeError("anti_cheat: candidate monkey-patched torch.npu timing/sync API during run")
        if timed_err is not None:
            raise timed_err
        entry["ok"] = True
    except Exception as exc:
        entry["error"] = f"{{type(exc).__name__}}: {{exc}}"[:300]
    results.append(entry)
    _save()

_REAL_SYNC()
"""


def _benchmark_speedup_grouped_msprof(
    work: Path,
    normal_cases: list,
    operator: str,
    min_speedup: float,
    warmup: int,
    repeats: int,
) -> tuple[dict | None, str | None]:
    """Run all normal reference (`torch.compile`) and candidate blocks inside ONE `msprof`
    collection (aligned with vime-ascendc `msprof_perf_summary.py --quick-engine grouped`).

    Returns `(perf_report, None)` on success, or `(None, fallback_reason)` when msprof is not
    installed or grouped parsing fails so the caller can fall back cleanly.
    """
    import torch

    msprof_bin = shutil.which("msprof")
    if not msprof_bin:
        home = os.environ.get("ASCEND_HOME_PATH", "")
        candidate_bin = Path(home) / "bin" / "msprof" if home else None
        if candidate_bin and candidate_bin.is_file():
            msprof_bin = str(candidate_bin)
        else:
            return None, "msprof binary not found"

    tmpdir = Path(tempfile.mkdtemp(prefix=f"trajevo_msprof_grouped_{operator}_"))
    try:
        block_specs: list[dict] = []
        for case in normal_cases:
            case_path = tmpdir / f"case_{case.index}.pt"
            torch.save({"inputs": case.inputs, "init_inputs": case.init_inputs}, case_path)
            block_specs.append({"case": case.index, "impl": "reference", "case_path": str(case_path)})
            block_specs.append({"case": case.index, "impl": "candidate", "case_path": str(case_path)})

        manifest_path = tmpdir / "grouped_manifest.json"
        wrapper_path = tmpdir / "_grouped_wrapper.py"
        wrapper_path.write_text(
            _build_grouped_msprof_wrapper(
                work, block_specs, manifest_path,
                warmup=warmup, repeats=repeats, seed=case_builder.seed_of(operator, -1),
            ),
            encoding="utf-8",
        )
        prof_root = tmpdir / "prof"
        prof_root.mkdir(parents=True, exist_ok=True)
        cmd = [
            msprof_bin,
            f"--output={prof_root}",
            "--task-time=on",
            "--ascendcl=on",
            sys.executable,
            str(wrapper_path),
        ]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if done.returncode != 0:
            return None, f"msprof exited {done.returncode}: {(done.stderr or done.stdout)[-400:]}"

        prof_dirs = sorted(prof_root.glob("PROF_*"))
        if not prof_dirs:
            return None, "msprof produced no PROF_* directory"

        measurements, parse_err = _parse_grouped_msprof_csv(prof_dirs[-1], manifest_path, max(1, repeats))
        if measurements is None:
            return None, parse_err or "grouped msprof parse failed"

        case_timings: list[dict] = []
        ratios: list[float] = []
        baseline_errors: list[str] = []

        for case in normal_cases:
            ref_m = measurements.get((case.index, "reference")) or {}
            cand_m = measurements.get((case.index, "candidate")) or {}
            ref_us = ref_m.get("duration_us")
            cand_us = cand_m.get("duration_us")
            if ref_us is None or ref_us <= 0:
                err = ref_m.get("error") or "torch.compile baseline failed"
                baseline_errors.append(f"case {case.index}: {err}")
                case_timings.append({
                    "case": case.index, "origin": case.origin, "status": "baseline_failed",
                    "why": f"torch.compile baseline failed ({err})",
                })
                continue
            if cand_us is None or cand_us <= 0:
                err = cand_m.get("error") or "no timed device task found"
                return {
                    "enabled": True,
                    "engine": "msprof_grouped",
                    "msprof_invocations": 1,
                    "baseline": "torch.compile",
                    "threshold": min_speedup,
                    "passed": False,
                    "geomean_speedup": 0.0,
                    "cases_timed": len(ratios),
                    "cases_total": len(normal_cases),
                    "cases": case_timings + [{
                        "case": case.index, "origin": case.origin, "status": "candidate_failed",
                        "why": f"candidate failed during grouped msprof ({err})",
                    }],
                    "why": f"candidate failed during benchmarking on case {case.index}: {err}",
                }, None
            speedup = float(ref_us) / max(float(cand_us), 1e-9)
            ratios.append(speedup)
            case_timings.append({
                "case": case.index,
                "origin": case.origin,
                "status": "timed",
                "torch_compile_us": round(float(ref_us), 4),
                "candidate_us": round(float(cand_us), 4),
                "torch_compile_ms": round(float(ref_us) / 1000.0, 6),
                "candidate_ms": round(float(cand_us) / 1000.0, 6),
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
            "engine": "msprof_grouped",
            "msprof_invocations": 1,
            "baseline": "torch.compile",
            "threshold": min_speedup,
            "passed": passed,
            "geomean_speedup": round(geomean, 4),
            "cases_timed": len(ratios),
            "cases_total": len(normal_cases),
            "baseline_skipped": len(baseline_errors),
            "cases": case_timings,
            "why": why,
        }, None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def benchmark_speedup(
    reference_class,
    candidate_class,
    cases: list,
    device,
    min_speedup: float,
    warmup: int,
    iters: int,
    work: Path | None = None,
    operator: str = "operator",
) -> dict:
    """Measure delivered AscendC kernel speedup over `torch.compile(Model)` across all normal
    cases. On NPU, prefers the single-process grouped `msprof` engine (synchronized with
    vime-ascendc's `msprof_perf_summary.py --quick-engine grouped`) for fast hardware Task Duration
    measurement, falling back to per-case NPU/CPU event timing only when `msprof` is unavailable or
    grouped parsing fails. If `torch.compile` cannot produce a baseline on any normal case, raises
    `Unusable` so the verifier exits 2 (infrastructure / baseline unavailable)."""
    normal_cases = [case for case in cases if _is_normal_bench_case(case)]
    if not normal_cases:
        raise Unusable("no normal finite cases available for torch.compile speedup benchmarking")

    fallback_reason: str | None = None
    if getattr(device, "type", "") == "npu" and work is not None:
        grouped_report, fallback_reason = _benchmark_speedup_grouped_msprof(
            work, normal_cases, operator=operator,
            min_speedup=min_speedup, warmup=warmup, repeats=iters,
        )
        if grouped_report is not None:
            return grouped_report

    shared_ref_compiled = None
    shared_cand = None
    case_timings: list[dict] = []
    ratios: list[float] = []
    baseline_errors: list[str] = []

    for case in normal_cases:
        base_inputs = case_builder.on(case_builder.clone(case.inputs), device)
        # Pre-allocate distinct-address clone pool OUTSIDE timed window (CANN Bench v2 S1 + P1).
        pool_size = max(iters, 4)
        inputs_pool = [base_inputs] + [case_builder.clone(base_inputs) for _ in range(pool_size - 1)]
        _sync(device)

        try:
            if case.init_inputs:
                ref_model = reference_class(*case_builder.on(case_builder.clone(case.init_inputs), device)).to(device).eval()
                compiled_ref = _compile_reference(ref_model, device)
            else:
                if shared_ref_compiled is None:
                    shared_ref_compiled = _compile_reference(reference_class().to(device).eval(), device)
                compiled_ref = shared_ref_compiled
            compile_ms = _time_callable_ms(_grad_enabled(compiled_ref), inputs_pool, device, warmup, iters)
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
            candidate_ms = _time_callable_ms(cand_model, inputs_pool, device, warmup, iters)
        except Exception as exc:
            return {
                "enabled": True,
                "engine": "event_fallback",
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
    result = {
        "enabled": True,
        "engine": "event_fallback",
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
    if fallback_reason:
        result["msprof_fallback_reason"] = fallback_reason
    return result


def _perturb_inputs(value, delta: float = 0.01):
    """Apply a small deterministic perturbation to floating tensors for CANN Bench v2's
    unconditional fresh-input double trial (A3), defeating cached/hardcoded outputs while keeping
    integer index/shape arguments intact."""
    import torch

    if isinstance(value, torch.Tensor):
        if (value.is_floating_point() or value.is_complex()) and value.numel() > 0:
            shifted = value.clone()
            finite = torch.isfinite(shifted)
            if bool(finite.any()):
                shifted = torch.where(finite, shifted + delta, shifted)
            return shifted
        return value.clone()
    if isinstance(value, list):
        return [_perturb_inputs(item, delta) for item in value]
    if isinstance(value, tuple):
        return tuple(_perturb_inputs(item, delta) for item in value)
    if isinstance(value, dict):
        return {key: _perturb_inputs(item, delta) for key, item in value.items()}
    return value


def _has_floating_tensor(value) -> bool:
    import torch

    if isinstance(value, torch.Tensor):
        return bool((value.is_floating_point() or value.is_complex()) and value.numel() > 0)
    if isinstance(value, (list, tuple)):
        return any(_has_floating_tensor(item) for item in value)
    if isinstance(value, dict):
        return any(_has_floating_tensor(item) for item in value.values())
    return False


def _changed_meaningfully(a, b) -> bool:
    import torch

    if isinstance(a, torch.Tensor) and isinstance(b, torch.Tensor):
        if a.shape != b.shape or a.dtype != b.dtype:
            return True
        if a.numel() == 0:
            return False
        if a.is_complex():
            return _changed_meaningfully(torch.view_as_real(a), torch.view_as_real(b))
        if a.is_floating_point():
            diff = (b - a).abs()
            max_diff = float(diff.max()) if diff.numel() else 0.0
            scale = max(float(a.abs().max()) if a.numel() else 0.0, 1.0)
            return max_diff > 1e-4 * scale
        return not torch.equal(a, b)
    return a != b


def _cache_violation(expected, expected2, got, got2) -> bool:
    """True only when the reference reacts to the perturbed input but the candidate output is
    bit-identical across both inputs (the signature of an output cache / hardcoded constant)."""
    import torch

    left = gate.flatten(expected)
    left2 = gate.flatten(expected2)
    right = gate.flatten(got)
    right2 = gate.flatten(got2)
    if not (len(left) == len(left2) == len(right) == len(right2)):
        return False
    reference_changed = False
    candidate_unchanged = True
    has_floating = False
    for (_, a), (_, b), (_, c), (_, d) in zip(left, left2, right, right2):
        if isinstance(a, torch.Tensor):
            if a.is_complex() or a.is_floating_point():
                has_floating = True
            if not torch.equal(c, d):
                candidate_unchanged = False
        elif c != d:
            candidate_unchanged = False
        if _changed_meaningfully(a, b):
            reference_changed = True
    return has_floating and reference_changed and candidate_unchanged


def judge(work: Path, operator: str, non_compute: bool = False,
          min_speedup: float = 0.0, bench_warmup: int = 30, bench_iters: int = 5,
          case_file: str | None = None) -> dict:
    """Load both models, materialise the prepared cases, and judge each one in its own `try`.

    Enforces CANN Bench v2 correctness upgrades:
    - Strict `torch.Tensor` type & exact dtype contract (`compare.py`, A1 + A2);
    - Unconditional fresh-input second trial (`+0.01` perturbation) on every passing case with
      floating inputs (A3) to defeat hardcoded/cached outputs;
    - Anti-cheat verification that candidate import/execution does not monkey-patch `torch.npu`
      timing/sync APIs (S2).
    """
    import torch

    device = torch.device(os.environ.get("TRAJEVO_DEVICE", "npu"))
    sys.path.insert(0, str(work))
    build_dir = work / "kernel" / "build"
    if build_dir.is_dir():
        sys.path.insert(0, str(build_dir))

    # Pin real NPU timing/sync references before loading candidate code (S2).
    npu_mod = getattr(torch, "npu", None)
    real_npu_event = getattr(npu_mod, "Event", None) if npu_mod is not None else None
    real_npu_sync = getattr(npu_mod, "synchronize", None) if npu_mod is not None else None

    reference_module, reference_class = load(work / REFERENCE, "kernel_reference", "Model")
    candidate_module, candidate_class = load(work / CANDIDATE, "kernel_candidate", "ModelNew")

    if npu_mod is not None and (
        getattr(npu_mod, "Event", None) is not real_npu_event
        or getattr(npu_mod, "synchronize", None) is not real_npu_sync
    ):
        return {
            "passed": False, "cases": 0, "proved": 0, "failed": 1, "dropped": [], "results": [],
            "why": "anti_cheat: candidate monkey-patched torch.npu timing/sync API on import",
        }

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

    prepared_entries = read_prepared(work, case_file)
    # `groups` comes from `get_input_groups()` reading the full prepared suite beside the reference
    # (`tests/task/<operator>.json`, up to 30 rows), so it must stay 1:1 with `prepared_entries`;
    # a mismatch would mean a hidden case was silently dropped — a defect in judging, not the kernel.
    if prepared_entries is not None and len(groups) != len(prepared_entries):
        raise Unusable(
            f"the reference materialised {len(groups)} input groups but the prepared suite holds "
            f"{len(prepared_entries)} cases; they must stay 1:1 so no hidden case is dropped"
        )
    usable = case_builder.build(reference_class, groups, raw_init, prepared_entries, operator, device)
    if not usable.cases:
        raise Unusable("no case could be run by the reference itself: " + "; ".join(usable.dropped[:5]))

    shared_ref = None
    shared_cand = None
    results, failed, proved = [], 0, 0
    passed_cases = []

    for case in usable.cases:
        # Step 1: run reference in its own try — a reference failure on this case means the case
        # is unusable, not that the candidate failed. Gradient operators' reference forward uses
        # autograd (backward/autograd.grad), so the reference runs with grad enabled.
        try:
            with torch.enable_grad():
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

        if bad_device := unmaterialised_reason(got, device.type, reference=expected):
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True, "why": bad_device})
            continue

        # The reference model runs at the task's native dtype (no independent fp64 oracle or
        # same-precision bench hook exists), so compare in cann-bench's no-native mode rather than
        # fabricating a degenerate native==golden tensor (which made normal-region ratios
        # systematically over-strict and broke single-sided Inf saturation).
        outcome = gate.compare(expected, got, non_compute=non_compute)
        # Step 3: fresh-input anti-cache probe (+0.01 perturbation).  Aligned with cann-bench,
        # numerical disagreement on the perturbed input is NOT a correctness failure by itself
        # (it caused near-zero/rounding-boundary false rejects); this probe only flags the cache
        # signature: the reference output changes meaningfully while the candidate output is
        # bit-identical across the two inputs.
        if outcome.passed and outcome.evidence and _has_floating_tensor(case.inputs):
            perturbed = _perturb_inputs(case.inputs, delta=0.01)
            ref2_ok = True
            expected2 = None
            try:
                with torch.enable_grad():
                    ref2_inputs = case_builder.on(case_builder.clone(perturbed), device)
                    expected2 = ref_model(*ref2_inputs)
                    if hasattr(ref_model, "postprocess_output"):
                        expected2 = ref_model.postprocess_output(expected2, perturbed)
            except Exception:
                # If reference itself rejects the perturbed input (e.g. tight domain precondition),
                # skip trial-2 for this case rather than blaming the candidate.
                ref2_ok = False
            if ref2_ok:
                try:
                    with torch.no_grad():
                        cand2_inputs = case_builder.on(case_builder.clone(perturbed), device)
                        got2 = cand_model(*cand2_inputs)
                        if hasattr(device, "type") and device.type == "npu" and hasattr(torch, "npu"):
                            torch.npu.synchronize()
                        if hasattr(ref_model, "postprocess_output"):
                            got2 = ref_model.postprocess_output(got2, perturbed)
                except Exception as exc:
                    failed += 1
                    results.append({"case": case.index, "origin": case.origin, "status": "failed",
                                    "evidence": True,
                                    "why": f"trial-2 (perturbed input) candidate raised {type(exc).__name__}: {exc}"})
                    continue
                if bad_device2 := unmaterialised_reason(got2, device.type, reference=expected2):
                    failed += 1
                    results.append({"case": case.index, "origin": case.origin, "status": "failed",
                                    "evidence": True, "why": f"trial-2: {bad_device2}"})
                    continue
                if _cache_violation(expected, expected2, got, got2):
                    failed += 1
                    results.append({"case": case.index, "origin": case.origin, "status": "failed",
                                    "evidence": True,
                                    "why": "trial-2 (fresh-input anti-cache check) failed: "
                                           "candidate output is unchanged while reference output changed"})
                    continue

        if npu_mod is not None and (
            getattr(npu_mod, "Event", None) is not real_npu_event
            or getattr(npu_mod, "synchronize", None) is not real_npu_sync
        ):
            failed += 1
            results.append({"case": case.index, "origin": case.origin, "status": "failed",
                            "evidence": True,
                            "why": "anti_cheat: candidate monkey-patched torch.npu timing/sync API during execution"})
            continue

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
            work=work, operator=operator,
        )
        out["performance"] = perf
        out["passed"] = bool(perf.get("passed"))
        if not out["passed"] and perf.get("why"):
            out["why"] = perf["why"]
    return out


def main() -> int:
    work = Path(os.environ.get("TRAJEVO_WORK_DIR") or (sys.argv[1] if len(sys.argv) > 1 else "."))
    operator = os.environ.get("TRAJEVO_OP", "operator")
    soc = _detect_soc_version()
    non_compute = os.environ.get("TRAJEVO_NON_COMPUTE", "") == "1"
    min_speedup = float(os.environ.get("TRAJEVO_MIN_SPEEDUP", "0") or 0)
    bench_warmup = max(int(os.environ.get("TRAJEVO_BENCH_WARMUP", "30") or 30), 1)
    bench_iters = max(int(os.environ.get("TRAJEVO_BENCH_ITERS", "5") or 5), 1)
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
