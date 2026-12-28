#!/usr/bin/env python3
"""Run CANN Bench strict precision self-verification on `{output_dir}`.

Why this script is needed alongside `evaluate_ascendc.sh`:
- Upstream `evaluate_ascendc.sh` compiles and installs `kernel/` and checks loose `allclose` with
  `matched_ratio >= 0.9` (which allows up to 10% of elements to exceed tolerance).
- Final independent judging uses CANN Bench (arXiv:2607.20518 §3) strict gates on every case:
  1. Reference `Model` (with autograd enabled, for gradient operators) and candidate `ModelNew`
     (under `torch.no_grad()`) both execute on NPU at native dtype.
  2. Each case runs in an isolated `try` block; cases on which `Model` itself raises are skipped
     with a recorded drop reason, while any candidate failure fails the suite.
  3. Floating outputs require `mean(e) < tau` AND `max(e) < 10 * tau` where
     `e_i = |cand_i - ref_i| / (|ref_i| + 1e-7)` and `tau` is `2^-10` (FP16), `2^-7` (BF16),
     `2^-13` (FP32); NaN and ±Inf positions and signs must agree 100%.
  4. Integer/boolean outputs require exact match (`--non-compute` requires bit-exact match across
     all dtypes, including floating bit patterns).
  5. Empty tensors (`numel == 0`) and all-non-finite tensors verify shape/dtype/device but do NOT
     count as positive pass evidence (`proved >= 1` required).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import sys

import torch

TOLERANCE = {
    torch.float16: 2.0 ** -10,
    torch.bfloat16: 2.0 ** -7,
    torch.float32: 2.0 ** -13,
    torch.float64: 2.0 ** -13,
}
DEFAULT_TOLERANCE = 2.0 ** -13
EPSILON = 1e-7


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load Python module from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _clone_to_device(value, device: torch.device):
    if isinstance(value, torch.Tensor):
        return value.detach().clone().to(device)
    if isinstance(value, tuple):
        return tuple(_clone_to_device(v, device) for v in value)
    if isinstance(value, list):
        return [_clone_to_device(v, device) for v in value]
    if isinstance(value, dict):
        return {k: _clone_to_device(v, device) for k, v in value.items()}
    return value


def _bytes_dtype(element_size: int) -> torch.dtype:
    return {1: torch.uint8, 2: torch.int16, 4: torch.int32, 8: torch.int64}[element_size]


def _check_non_finite(ref: torch.Tensor, cand: torch.Tensor) -> str | None:
    ref_nan, cand_nan = torch.isnan(ref), torch.isnan(cand)
    if not torch.equal(ref_nan, cand_nan):
        return f"NaN mismatch (ref={int(ref_nan.sum())}, cand={int(cand_nan.sum())})"
    ref_inf, cand_inf = torch.isinf(ref), torch.isinf(cand)
    if not torch.equal(ref_inf, cand_inf):
        return f"Inf mismatch (ref={int(ref_inf.sum())}, cand={int(cand_inf.sum())})"
    if bool(ref_inf.any()) and not torch.equal(torch.sign(ref[ref_inf]), torch.sign(cand[cand_inf])):
        return "Inf sign mismatch"
    return None


def _perturb_floats(value, delta: float):
    """Apply a small uniform perturbation (`+delta`) to finite floating tensors for CANN Bench's
    two-trial anti-caching verification."""
    if isinstance(value, torch.Tensor):
        if value.is_floating_point() and value.numel() > 0:
            return value + delta
        return value
    if isinstance(value, tuple):
        return tuple(_perturb_floats(v, delta) for v in value)
    if isinstance(value, list):
        return [_perturb_floats(v, delta) for v in value]
    if isinstance(value, dict):
        return {k: _perturb_floats(v, delta) for k, v in value.items()}
    return value


def _compare_tensor(
    ref: torch.Tensor, cand: torch.Tensor, where: str, *, non_compute: bool, expect_npu: bool
) -> tuple[bool, bool, str]:
    # Strict class identity check (`type(cand) is torch.Tensor`) following CANN Bench §3 to block
    # FakeTensor subclasses or lazy wrappers.
    if type(cand) is not torch.Tensor:
        return False, True, f"{where}: expected exact torch.Tensor, got {type(cand).__name__}"
    if expect_npu and cand.device.type != "npu":
        return False, True, f"{where}: candidate output is on {cand.device}, expected npu"
    if ref.dtype != cand.dtype:
        return False, True, f"{where}: dtype mismatch (ref={ref.dtype}, cand={cand.dtype})"
    if ref.shape != cand.shape:
        return False, True, f"{where}: shape mismatch (ref={tuple(ref.shape)}, cand={tuple(cand.shape)})"
    if ref.numel() == 0:
        return True, False, ""

    ref_cpu, cand_cpu = ref.detach().to("cpu"), cand.detach().to("cpu")
    if non_compute:
        if ref_cpu.is_floating_point() or ref_cpu.is_complex():
            if nf := _check_non_finite(ref_cpu, cand_cpu):
                return False, True, f"{where}: {nf}"
            finite = torch.isfinite(ref_cpu) & torch.isfinite(cand_cpu)
            if int(finite.sum()) == 0:
                return True, False, ""
            view_dt = _bytes_dtype(ref_cpu.element_size())
            if not torch.equal(ref_cpu[finite].view(view_dt), cand_cpu[finite].view(view_dt)):
                diff = int((ref_cpu[finite].view(view_dt) != cand_cpu[finite].view(view_dt)).sum())
                return False, True, f"{where}: {diff} elements differ bit-for-bit"
            return True, True, ""
        if not torch.equal(ref_cpu, cand_cpu):
            diff = int((ref_cpu != cand_cpu).sum())
            return False, True, f"{where}: {diff} elements differ"
        return True, True, ""

    if ref_cpu.is_floating_point():
        if nf := _check_non_finite(ref_cpu, cand_cpu):
            return False, True, f"{where}: {nf}"
        finite = torch.isfinite(ref_cpu) & torch.isfinite(cand_cpu)
        if int(finite.sum()) == 0:
            return True, False, ""
        left = ref_cpu[finite].to(torch.float32)
        right = cand_cpu[finite].to(torch.float32)
        err = (right - left).abs() / (left.abs() + EPSILON)
        mean_e, max_e = float(err.mean()), float(err.max())
        tau = TOLERANCE.get(ref_cpu.dtype, DEFAULT_TOLERANCE)
        if not math.isfinite(mean_e) or not math.isfinite(max_e) or mean_e >= tau or max_e >= 10.0 * tau:
            return (
                False,
                True,
                f"{where}: MERE={mean_e:.3e} (limit {tau:.3e}), MARE={max_e:.3e} (limit {10.0 * tau:.3e})",
            )
        return True, True, ""

    if not torch.equal(ref_cpu, cand_cpu):
        diff = int((ref_cpu != cand_cpu).sum())
        return False, True, f"{where}: {diff}/{ref_cpu.numel()} integer/bool elements differ"
    return True, True, ""


def _compare_outputs(ref, cand, where: str, *, non_compute: bool, expect_npu: bool) -> tuple[bool, bool, str]:
    if isinstance(ref, torch.Tensor):
        return _compare_tensor(ref, cand, where, non_compute=non_compute, expect_npu=expect_npu)
    if isinstance(ref, (tuple, list)):
        if not isinstance(cand, (tuple, list)) or len(ref) != len(cand):
            return False, True, f"{where}: output tuple/list length mismatch"
        any_evidence = False
        for i, (r_item, c_item) in enumerate(zip(ref, cand)):
            ok, ev, reason = _compare_outputs(
                r_item, c_item, f"{where}[{i}]", non_compute=non_compute, expect_npu=expect_npu
            )
            any_evidence = any_evidence or ev
            if not ok:
                return False, True, reason
        return True, any_evidence, ""
    if ref != cand:
        return False, True, f"{where}: scalar mismatch (ref={ref!r}, cand={cand!r})"
    return True, True, ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_dir", type=Path, help="Operator output directory containing model.py & model_new_ascendc.py")
    parser.add_argument("--candidate", default="model_new_ascendc.py",
                        help="Candidate file inside task_dir (default: model_new_ascendc.py)")
    parser.add_argument("--non-compute", action="store_true",
                        help="Require bit-exact comparison across all dtypes")
    parser.add_argument("--two-trial", action="store_true",
                        help="Run a second trial with +0.01 perturbation on floating inputs (CANN Bench anti-caching check)")
    parser.add_argument("--perturb", type=float, default=0.01,
                        help="Floating-point perturbation added in --two-trial mode (default: 0.01)")
    parser.add_argument("--cpu", action="store_true",
                        help="Allow CPU execution (for dry-run unit tests when NPU is absent)")
    args = parser.parse_args()

    task_dir = args.task_dir.resolve()
    sys.path.insert(0, str(task_dir))
    ref_path = task_dir / "model.py"
    cand_path = task_dir / args.candidate
    if not ref_path.is_file() or not cand_path.is_file():
        print(json.dumps({"passed": False, "reason": f"missing {ref_path.name} or {cand_path.name}"}))
        return 1

    use_npu = (not args.cpu) and hasattr(torch, "npu") and torch.npu.is_available()
    if not args.cpu and not use_npu:
        print(json.dumps({"passed": False, "reason": "NPU device is not available"}))
        return 2
    device = torch.device("npu" if use_npu else "cpu")

    ref_mod = _load_module("self_verify_ref", ref_path)
    cand_mod = _load_module("self_verify_cand", cand_path)
    if not hasattr(ref_mod, "get_input_groups"):
        print(json.dumps({"passed": False, "reason": "model.py has no get_input_groups()"}))
        return 1

    groups = list(ref_mod.get_input_groups())
    init_inputs = list(ref_mod.get_init_inputs()) if hasattr(ref_mod, "get_init_inputs") else []
    per_case_inits = (
        list(ref_mod.get_init_inputs_per_case())
        if hasattr(ref_mod, "get_init_inputs_per_case")
        else [init_inputs] * len(groups)
    )

    dropped: list[str] = []
    failures: list[str] = []
    ran = 0
    proved = 0

    trials = [(0, 0.0)] + ([(1, args.perturb)] if args.two_trial else [])
    for trial_idx, delta in trials:
        for idx, (raw_inputs, case_init) in enumerate(zip(groups, per_case_inits)):
            inputs = _perturb_floats(raw_inputs, delta) if delta != 0.0 else raw_inputs
            tag = f"case {idx}" if trial_idx == 0 else f"case {idx} (trial 2, +{delta})"
            try:
                ref_model = ref_mod.Model(*_clone_to_device(case_init, device)).to(device).eval()
                # Gradient operators' reference forward uses autograd (backward/autograd.grad),
                # so the reference runs with grad enabled while the candidate stays under no_grad.
                with torch.enable_grad():
                    ref_out = ref_model(*_clone_to_device(inputs, device))
                if use_npu:
                    torch.npu.synchronize()
            except Exception as exc:
                dropped.append(f"{tag}: reference raised {type(exc).__name__}: {exc}")
                continue

            ran += 1
            try:
                cand_model = cand_mod.ModelNew(*_clone_to_device(case_init, device)).to(device).eval()
                with torch.no_grad():
                    cand_out = cand_model(*_clone_to_device(inputs, device))
                if use_npu:
                    torch.npu.synchronize()
            except Exception as exc:
                failures.append(f"{tag}: candidate raised {type(exc).__name__}: {exc}")
                continue

            ok, ev, reason = _compare_outputs(
                ref_out, cand_out, tag, non_compute=args.non_compute, expect_npu=use_npu
            )
            if not ok:
                failures.append(reason)
            elif ev:
                proved += 1

    passed = ran > 0 and proved > 0 and not failures
    report = {
        "passed": passed,
        "trials": len(trials),
        "total_groups": len(groups),
        "cases_ran": ran,
        "proved": proved,
        "dropped_count": len(dropped),
        "failed_count": len(failures),
        "dropped": dropped[:5],
        "failures": failures[:10],
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
