#!/usr/bin/env python3
"""Does the delivered kernel compute what the reference computes?

The gate is aligned with `hicann/cann-bench`'s accuracy comparison
(`src/kernel_eval/utils/compare.py`, `utils/thresholds.py`, and
`docs/spec/benchmark_spec*.md §4.4`):

    e_i = |cand_i - ref_i| / (|ref_i| + 1e-7)

    overall pass:   mean(e) < tau and max(e) < 10 * tau
    after failure:  split into normal / small-value / cancellation regions
      - normal:     without a same-precision `native` reference keep the two-way bound
                    (MARE <= 10*tau); when supplied, compare MARE/MERE ratios against native
                    (MARE_ratio <= 5, MERE_ratio <= 1.5)
      - small:      |golden| < small_value_threshold -> ErrorCount ratio vs native <= 2
      - cancel:     |output| near 0 and |golden| in the dtype's cancellation band ->
                    ErrorCount ratio vs native <= 2
    NaN positions must match exactly; one-sided infinities are saturated to the dtype's signed
    max-finite value before comparison (both-inf sign must match).

`non_compute` operators (data movement, cast, copy) must match bit for bit instead: an operator
that only moves or reinterprets bits has no rounding to forgive.  Structural checks (exact
`torch.Tensor`, shape, strict dtype, contiguous output layout) happen before numeric comparison.

Standard library and torch only; it runs in the verifier's environment.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import torch

# Threshold tables copied from cann-bench `src/kernel_eval/utils/thresholds.py`.
PRECISION_THRESHOLDS: dict[str, float] = {
    "float16": 2.0 ** -10,
    "bfloat16": 2.0 ** -7,
    "float32": 2.0 ** -13,
    "float64": 2.0 ** -13,
    "hifloat32": 2.0 ** -11,
    "float8_e4m3fn": 2.0 ** -3,
    "float8_e5m2": 2.0 ** -2,
    "int8": 0.0,
    "int16": 0.0,
    "int32": 0.0,
    "int64": 0.0,
    "uint8": 0.0,
    "uint16": 0.0,
    "uint32": 0.0,
    "uint64": 0.0,
}

SMALL_VALUE_THRESHOLDS: dict[str, float] = {
    "float16": 2.0 ** -11,
    "bfloat16": 2.0 ** -8,
    "float32": 2.0 ** -14,
    "float64": 2.0 ** -14,
    "hifloat32": 2.0 ** -12,
    "float8_e4m3fn": 2.0 ** -4,
    "float8_e5m2": 2.0 ** -3,
}

SMALL_VALUE_ERROR_THRESHOLDS: dict[str, float] = {
    "float16": 2.0 ** -16,
    "bfloat16": 2.0 ** -16,
    "float32": 2.0 ** -30,
    "float64": 2.0 ** -30,
    "hifloat32": 2.0 ** -28,
    "float8_e4m3fn": 2.0 ** -6,
    "float8_e5m2": 2.0 ** -5,
}

CANCEL_BOUNDARY_THRESHOLDS: dict[str, float] = {
    "float32": 2.0 ** -8,
    "float64": 2.0 ** -8,
    "float16": 2.0 ** -5,
    "bfloat16": 2.0 ** -3,
    "hifloat32": 2.0 ** -8,
    "float8_e4m3fn": 2.0 ** -1,
    "float8_e5m2": 2.0 ** -0,
}

CANCEL_ZERO_THRESHOLDS: dict[str, float] = {
    "float32": 2.0 ** -8,
    "float64": 2.0 ** -8,
    "float16": 2.0 ** -5,
    "bfloat16": 2.0 ** -3,
    "hifloat32": 2.0 ** -8,
    "float8_e4m3fn": 2.0 ** -1,
    "float8_e5m2": 2.0 ** -0,
}

# Name-keyed aliases kept for callers/tests that pass short dtype strings.
_DTYPE_ALIASES = {
    "fp16": "float16",
    "bf16": "bfloat16",
    "fp32": "float32",
    "fp64": "float64",
    "fp8_e4m3": "float8_e4m3fn",
    "float8_e4m3": "float8_e4m3fn",
    "float8_e4m3fnuz": "float8_e4m3fn",
    "fp8_e5m2": "float8_e5m2",
    "float8_e5m2fn": "float8_e5m2",
    "float8_e5m2fnuz": "float8_e5m2",
}

_MAX_FINITE = {
    "float16": 65504.0,
    "bfloat16": 3.3895313892515355e38,
    "float32": 3.4028234663852886e38,
    "float64": 1.7976931348623157e308,
    "hifloat32": 3.4028234663852886e38,
    "float8_e4m3fn": 448.0,
    "float8_e5m2": 57344.0,
}

# CANN Bench v2 packed FP4 tensor dtypes verified as exact uint8 bytes and shape.
PACKED_FP4_DTYPES: frozenset[object] = frozenset(
    dt for name in ("float4_e2m1fn_x2", "float4_e1m2fn_x2")
    if (dt := getattr(torch, name, None)) is not None
)

# Backwards-compatible dtype-keyed view (and string aliases) used by existing callers.
TOLERANCE: dict[object, float] = dict(PRECISION_THRESHOLDS)
for _name, _value in PRECISION_THRESHOLDS.items():
    _dt = getattr(torch, _name, None)
    if _dt is not None:
        TOLERANCE[_dt] = _value
        if isinstance(_dt, str):
            TOLERANCE[_dt] = _value
SMALL_VALUE_GUARD: dict[object, tuple[float, float]] = {}
for _name, _thr in SMALL_VALUE_THRESHOLDS.items():
    _dt = getattr(torch, _name, None)
    _entry = (_thr, SMALL_VALUE_ERROR_THRESHOLDS[_name])
    SMALL_VALUE_GUARD[_name] = _entry
    if _dt is not None:
        SMALL_VALUE_GUARD[_dt] = _entry

_NORMAL_MARE_RATIO_LIMIT = 5.0
_NORMAL_MERE_RATIO_LIMIT = 1.5
_MARE_THRESHOLD_MULTIPLIER = 10.0
_RELATIVE_ERROR_EPSILON = 1e-7
_NORMAL_RATIO_REL_TOL = 1e-12
DEFAULT_TOLERANCE = 2.0 ** -13


@dataclass
class Verdict:
    """What one comparison found. `evidence` is false when the comparison proves nothing — an
    output with no elements says only that the shapes agree."""
    passed: bool
    evidence: bool = True
    reason: str = ""
    mean_error: float | None = None
    max_error: float | None = None

    def __bool__(self) -> bool:
        return self.passed


@dataclass
class Outcome:
    """What a whole case found, over every output it produced."""
    passed: bool
    evidence: bool
    reasons: list[str] = field(default_factory=list)

    @property
    def why(self) -> str:
        return "; ".join(self.reasons)


def _dtype_name(dtype) -> str:
    if isinstance(dtype, str):
        name = dtype.lower().replace("torch.", "")
    else:
        name = getattr(dtype, "name", None)
        if not isinstance(name, str):
            name = str(dtype).lower().replace("torch.", "")
        else:
            name = name.lower()
    return _DTYPE_ALIASES.get(name, name)


def tolerance(dtype) -> float:
    return PRECISION_THRESHOLDS.get(_dtype_name(dtype), DEFAULT_TOLERANCE)


def _small_value_threshold(dtype) -> float:
    return SMALL_VALUE_THRESHOLDS.get(_dtype_name(dtype), SMALL_VALUE_THRESHOLDS["float32"])


def _small_value_error(dtype) -> float:
    return SMALL_VALUE_ERROR_THRESHOLDS.get(_dtype_name(dtype), SMALL_VALUE_ERROR_THRESHOLDS["float32"])


def _cancel_boundary(dtype) -> float:
    return CANCEL_BOUNDARY_THRESHOLDS.get(_dtype_name(dtype), CANCEL_BOUNDARY_THRESHOLDS["float32"])


def _cancel_zero_threshold(dtype) -> float:
    return CANCEL_ZERO_THRESHOLDS.get(_dtype_name(dtype), CANCEL_ZERO_THRESHOLDS["float32"])


def _max_finite(dtype) -> float:
    name = _dtype_name(dtype)
    finfo = getattr(torch, "finfo", None)
    if callable(finfo):
        try:
            return float(finfo(dtype).max)
        except Exception:
            pass
    return _MAX_FINITE.get(name, _MAX_FINITE["float32"])


def _to_host(tensor, dtype):
    value = tensor.detach()
    cpu = getattr(value, "cpu", None)
    if callable(cpu):
        value = cpu()
    return value.to(dtype)


def _as_float(value) -> float:
    item = getattr(value, "item", None)
    if callable(item):
        return float(item())
    return float(value)


def _count(mask) -> int:
    return int(_as_float(mask.sum()))


def _mean(values) -> float:
    return _as_float(values.mean())


def _max(values) -> float:
    return _as_float(values.max())


def _any(mask) -> bool:
    return bool(mask.any())


def _ratio_passed(ratio: float, limit: float) -> bool:
    return math.isfinite(ratio) and (
        ratio < limit or math.isclose(ratio, limit, rel_tol=_NORMAL_RATIO_REL_TOL, abs_tol=0.0)
    )


def _non_contiguous_reason(candidate: torch.Tensor) -> str | None:
    check = getattr(candidate, "is_contiguous", None)
    if not callable(check):
        return None
    try:
        ok = bool(check())
    except Exception:
        return None
    if ok:
        return None
    stride = getattr(candidate, "stride", None)
    stride_text = f", stride={tuple(stride())}" if callable(stride) else ""
    return (f"output memory layout is non-contiguous: shape={tuple(candidate.shape)}"
            f"{stride_text}; the operator must return a contiguous tensor")


def non_finite(reference: torch.Tensor, candidate: torch.Tensor) -> str | None:
    """NaN masks must agree; one-sided infinities are handled by saturation in `compare_floats`.
    Kept for bit-exact float comparisons that need exact non-finite masks."""
    reference_nan, candidate_nan = torch.isnan(reference), torch.isnan(candidate)
    if not torch.equal(reference_nan, candidate_nan):
        return (f"NaN in different places: reference has {_count(reference_nan)}, "
                f"this kernel {_count(candidate_nan)}, of {reference.numel()}")
    reference_inf, candidate_inf = torch.isinf(reference), torch.isinf(candidate)
    if not torch.equal(reference_inf, candidate_inf):
        return (f"infinities in different places: reference has {_count(reference_inf)}, "
                f"this kernel {_count(candidate_inf)}")
    if _any(reference_inf) and not torch.equal(torch.sign(reference[reference_inf]),
                                                torch.sign(candidate[candidate_inf])):
        return "an infinity with the wrong sign"
    return None


def _normal_inf_check(golden_fp64, output_fp64, native_fp64, mask, ratio_floor, dtype):
    """Pointwise cann-bench native-Inf ratio check after saturating infinities."""
    max_finite = _max_finite(dtype)
    golden_vals = golden_fp64[mask]
    output_vals = output_fp64[mask]
    native_vals = native_fp64[mask]

    def _saturate(values):
        values_inf = torch.isinf(values)
        if not _any(values_inf):
            return values
        return torch.where(values_inf, torch.sign(values) * max_finite, values)

    golden_sat = _saturate(golden_vals)
    native_sat = _saturate(native_vals)
    denom = golden_sat.abs() + _RELATIVE_ERROR_EPSILON
    rel_npu = (output_vals - golden_sat).abs() / denom
    rel_native = (native_sat - golden_sat).abs() / denom
    ratio = rel_npu / torch.maximum(rel_native, torch.full_like(rel_native, ratio_floor)) \
        if hasattr(torch, "maximum") else None
    if ratio is None:
        return True
    failed = ~(torch.isfinite(ratio) & (ratio <= _NORMAL_MARE_RATIO_LIMIT))
    return not _any(failed)


def compare_floats(reference: torch.Tensor, candidate: torch.Tensor, where: str,
                   native: torch.Tensor | None = None) -> Verdict:
    """cann-bench MERE/MARE + small-value/cancellation/normal fallback comparison."""
    target_dtype = reference.dtype
    golden = _to_host(reference, torch.float64)
    output = _to_host(candidate, torch.float64)
    native_fp64 = _to_host(native, torch.float64) if native is not None else None

    # NaN position must match exactly.
    golden_nan, output_nan = torch.isnan(golden), torch.isnan(output)
    if not torch.equal(golden_nan, output_nan):
        return Verdict(False, reason=(
            f"{where}: NaN in different places: reference has {_count(golden_nan)}, "
            f"this kernel {_count(output_nan)}, of {golden.numel()}"))

    # Inf handling aligned with cann-bench: saturate one-sided infinities to signed max finite;
    # both-sided infinities must have the same sign and are excluded from numeric stats.
    golden_inf, output_inf = torch.isinf(golden), torch.isinf(output)
    both_inf = golden_inf & output_inf
    if _any(golden_inf) or _any(output_inf):
        only_golden_inf = golden_inf & ~output_inf
        only_output_inf = output_inf & ~golden_inf
        if _any(only_golden_inf) or _any(only_output_inf):
            max_finite = _max_finite(target_dtype)
            if _any(only_output_inf):
                output = torch.where(only_output_inf, torch.sign(output) * max_finite, output)
            if _any(only_golden_inf):
                golden = torch.where(only_golden_inf, torch.sign(golden) * max_finite, golden)
        if _any(both_inf):
            if not torch.equal(torch.sign(golden[both_inf]), torch.sign(output[both_inf])):
                return Verdict(False, reason=f"{where}: an infinity with the wrong sign")

    abs_diff = (output - golden).abs()
    golden_abs = golden.abs()
    relative_error = abs_diff / (golden_abs + _RELATIVE_ERROR_EPSILON)
    # Match cann-bench: a point is in the statistics only when its relative error is finite,
    # excluding matching infinities and fp64 overflow edges where |output-golden| overflows.
    valid_mask = torch.isfinite(relative_error) & ~both_inf
    valid_total = _count(valid_mask)
    if valid_total == 0:
        return Verdict(True, evidence=False,
                       reason=f"{where}: nothing finite to compare ({golden.numel()} elements)")

    valid_rel = relative_error[valid_mask]
    overall_mere = _mean(valid_rel)
    overall_mare = _max(valid_rel)
    limit = tolerance(target_dtype)
    mare_limit = _MARE_THRESHOLD_MULTIPLIER * limit

    if math.isfinite(overall_mere) and math.isfinite(overall_mare) \
            and overall_mere < limit and overall_mare < mare_limit:
        return Verdict(True, mean_error=overall_mere, max_error=overall_mare)

    if not (math.isfinite(overall_mere) and math.isfinite(overall_mare)):
        return Verdict(False, reason=f"{where}: the error itself is not a number")

    # Small-value fallback: ErrorCount_npu / max(ErrorCount_cpu, 1) <= 2.
    sv_threshold = _small_value_threshold(target_dtype)
    sv_error = _small_value_error(target_dtype)
    small_mask = (golden_abs < sv_threshold) & valid_mask
    small_total = _count(small_mask)
    npu_small_errors = _count(small_mask & (abs_diff > sv_error))
    cpu_diff = (native_fp64 - golden).abs() if native_fp64 is not None else None
    cpu_small_errors = _count(small_mask & (cpu_diff > sv_error)) if cpu_diff is not None else 0
    small_passed = (small_total == 0
                    or npu_small_errors / max(cpu_small_errors, 1) <= 2)

    # Cancellation fallback: |output| near 0 while |golden| is in the cancellation band.
    cancel_boundary = _cancel_boundary(target_dtype)
    cancel_zero = _cancel_zero_threshold(target_dtype)
    cancel_mask = ((output.abs() < cancel_zero)
                   & (golden_abs < cancel_boundary)
                   & (golden_abs >= sv_threshold)
                   & valid_mask)
    cancel_total = _count(cancel_mask)
    npu_cancel_errors = _count(cancel_mask & (relative_error > mare_limit))
    if cpu_diff is not None:
        cpu_relative_error = cpu_diff / (golden_abs + _RELATIVE_ERROR_EPSILON)
        cpu_cancel_errors = _count(cancel_mask & (cpu_relative_error > mare_limit))
    else:
        cpu_cancel_errors = 0
    cancel_passed = (cancel_total == 0
                     or npu_cancel_errors / max(cpu_cancel_errors, 1) <= 2)

    # Normal-region fallback.
    normal_region = valid_mask & ~small_mask & ~cancel_mask
    normal_passed = True
    normal_mare = normal_mere = None
    if native_fp64 is None:
        normal_total = _count(normal_region)
        if normal_total > 0:
            normal_rel = relative_error[normal_region]
            normal_mare = _max(normal_rel)
            normal_mere = _mean(normal_rel)
            # cann-bench no-native two-way branch.
            normal_passed = math.isfinite(normal_mare) and normal_mare <= mare_limit
    else:
        native_finite = torch.isfinite(native_fp64)
        native_inf = torch.isinf(native_fp64)
        native_nan = torch.isnan(native_fp64)
        finite_region = normal_region & native_finite
        normal_total = _count(finite_region)
        if normal_total > 0:
            normal_rel = relative_error[finite_region]
            normal_mare = _max(normal_rel)
            normal_mere = _mean(normal_rel)
            if math.isfinite(normal_mere) and math.isfinite(normal_mare) \
                    and normal_mere < limit and normal_mare < mare_limit:
                normal_passed = True
            else:
                native_rel = cpu_relative_error[finite_region]
                native_mare = _max(native_rel)
                native_mere = _mean(native_rel)
                if not math.isfinite(native_mare) or not math.isfinite(native_mere):
                    normal_passed = False
                else:
                    default_threshold = tolerance(target_dtype)
                    ratio_floor = sv_threshold
                    if 0 < limit < default_threshold:
                        ratio_floor *= limit / default_threshold
                    mare_ratio = normal_mare / max(native_mare, ratio_floor)
                    mere_ratio = normal_mere / max(native_mere, ratio_floor)
                    normal_passed = (_ratio_passed(mare_ratio, _NORMAL_MARE_RATIO_LIMIT)
                                     and _ratio_passed(mere_ratio, _NORMAL_MERE_RATIO_LIMIT))
        if normal_passed:
            native_nan_mask = normal_region & native_nan
            if _any(native_nan_mask):
                nan_rel = relative_error[native_nan_mask]
                nan_mare, nan_mere = _max(nan_rel), _mean(nan_rel)
                normal_passed = (math.isfinite(nan_mere) and math.isfinite(nan_mare)
                                 and nan_mere < limit and nan_mare < mare_limit)
        if normal_passed and _any(native_inf):
            normal_inf_mask = normal_region & native_inf
            if _any(normal_inf_mask):
                ratio_floor = sv_threshold
                default_threshold = tolerance(target_dtype)
                if 0 < limit < default_threshold:
                    ratio_floor *= limit / default_threshold
                normal_passed = _normal_inf_check(
                    golden, output, native_fp64, normal_inf_mask, ratio_floor, target_dtype)

    passed = normal_passed and small_passed and cancel_passed
    if passed:
        return Verdict(True, mean_error=overall_mere, max_error=overall_mare)
    details = (f"{where}: mean relative error {overall_mere:.3e} (limit {limit:.3e}), "
               f"largest {overall_mare:.3e} (limit {mare_limit:.3e})")
    if not small_passed:
        details += f"; small-value errors {npu_small_errors}/{small_total}"
    if not cancel_passed:
        details += f"; cancellation errors {npu_cancel_errors}/{cancel_total}"
    if not normal_passed:
        if normal_mare is not None:
            details += (f"; normal region mean {normal_mere:.3e}, "
                        f"largest {normal_mare:.3e}")
        else:
            details += "; normal region failed"
    return Verdict(False, mean_error=overall_mere, max_error=overall_mare, reason=details)


def compare_bit_exact(reference: torch.Tensor, candidate: torch.Tensor, where: str) -> Verdict:
    """Bit-for-bit equality across any dtype, including floating-point bit patterns and packed
    FP4 tensors viewed as uint8 bytes."""
    if reference.dtype in PACKED_FP4_DTYPES:
        left_b = reference.contiguous().view(torch.uint8)
        right_b = candidate.contiguous().view(torch.uint8)
        if torch.equal(left_b, right_b):
            return Verdict(True)
        wrong = _count(left_b != right_b)
        return Verdict(False, reason=f"{where}: {wrong} of {left_b.numel()} packed FP4 bytes differ")
    if reference.is_floating_point() or reference.is_complex():
        contiguous = getattr(reference, "contiguous", None)
        left_src = contiguous() if callable(contiguous) else reference
        contiguous_c = getattr(candidate, "contiguous", None)
        right_src = contiguous_c() if callable(contiguous_c) else candidate
        left = left_src.view(bytes_view_dtype(reference.element_size()))
        right = right_src.view(bytes_view_dtype(candidate.element_size()))
        finite = torch.isfinite(reference) & torch.isfinite(candidate)
        has_finite = _any(finite)
        if torch.equal(left, right):
            return Verdict(True, evidence=has_finite,
                           reason="" if has_finite else
                           f"{where}: nothing finite to compare ({reference.numel()} elements)")
        wrong = _count(left != right)
        return Verdict(False, reason=f"{where}: {wrong} of {reference.numel()} elements differ in bits")
    if torch.equal(reference, candidate):
        return Verdict(True)
    wrong = _count(reference != candidate)
    return Verdict(False, reason=f"{where}: {wrong} of {reference.numel()} elements differ")


def bytes_view_dtype(element_size: int) -> torch.dtype:
    return {1: torch.uint8, 2: torch.int16, 4: torch.int32, 8: torch.int64}[element_size]


def compare_tensor(reference: torch.Tensor, candidate: torch.Tensor, where: str,
                   non_compute: bool = False, native: torch.Tensor | None = None) -> Verdict:
    """One output tensor. Shape, strict `torch.Tensor` type, contiguous layout, and exact dtype
    come first: an output of the wrong shape, subclass proxy, non-contiguous view or upcast dtype
    is rejected immediately."""
    if type(candidate) is not torch.Tensor:
        return Verdict(False, reason=f"{where}: returned {type(candidate).__name__}, must be exact torch.Tensor")
    if reference.shape != candidate.shape:
        return Verdict(False, reason=f"{where}: shape {tuple(candidate.shape)}, expected {tuple(reference.shape)}")
    if reference.dtype != candidate.dtype:
        return Verdict(False, reason=f"{where}: dtype {candidate.dtype}, expected {reference.dtype} (strict dtype contract)")
    if layout := _non_contiguous_reason(candidate):
        return Verdict(False, reason=f"{where}: {layout}")
    if native is not None and isinstance(native, torch.Tensor) and native.shape != reference.shape:
        return Verdict(False, reason=(
            f"{where}: same-precision reference shape {tuple(native.shape)}, "
            f"expected {tuple(reference.shape)}"))
    if reference.numel() == 0:
        # Nothing was computed, so nothing about the arithmetic is settled. Saying "passed" here and
        # counting it would let a kernel be accepted on the strength of shapes alone.
        return Verdict(True, evidence=False, reason=f"{where}: no elements")
    left, right = reference.detach(), candidate.detach()
    if left.dtype in PACKED_FP4_DTYPES:
        return compare_bit_exact(left, right, where)
    if non_compute:
        if left.is_complex():
            return compare_bit_exact(torch.view_as_real(left), torch.view_as_real(right), where)
        return compare_bit_exact(left, right, where)
    if left.is_complex():
        native_parts = None
        if native is not None:
            native_parts = torch.view_as_real(native.detach())
        return compare_floats(torch.view_as_real(left), torch.view_as_real(right), where,
                              native=native_parts)
    if left.dtype == torch.bool or not left.is_floating_point():
        return compare_bit_exact(left, right, where)
    return compare_floats(left, right, where, native=native)


def flatten(value, where: str = "output") -> list[tuple[str, object]]:
    """Every tensor an output holds, named by where it sits in it."""
    if isinstance(value, torch.Tensor):
        return [(where, value)]
    if isinstance(value, (list, tuple)):
        return [item for index, part in enumerate(value) for item in flatten(part, f"{where}[{index}]")]
    if isinstance(value, dict):
        return [item for key, part in sorted(value.items()) for item in flatten(part, f"{where}[{key!r}]")]
    return [(where, value)]


def compare(reference, candidate, non_compute: bool = False, native=None) -> Outcome:
    """What one case found. A case is evidence only if something in it was actually compared."""
    try:
        return _compare_impl(reference, candidate, non_compute=non_compute, native=native)
    except Exception as exc:
        return Outcome(False, True, [f"comparison failed ({type(exc).__name__}: {exc})"])


def _compare_impl(reference, candidate, non_compute: bool = False, native=None) -> Outcome:
    left, right = flatten(reference), flatten(candidate)
    if len(left) != len(right):
        return Outcome(False, True, [f"the kernel returned {len(right)} outputs, expected {len(left)}"])
    if [where for where, _ in left] != [where for where, _ in right]:
        return Outcome(False, True, ["the kernel returned outputs with a different structure"])
    native_items = flatten(native) if native is not None else None
    if native_items is not None and len(native_items) != len(left):
        return Outcome(False, True, [
            f"the same-precision reference returned {len(native_items)} outputs, expected {len(left)}"])
    native_map = dict(native_items) if native_items is not None else {}
    passed, evidence, reasons = True, False, []
    for (where, expected), (_, got) in zip(left, right):
        if not isinstance(expected, torch.Tensor):
            if isinstance(got, torch.Tensor):
                passed = False
                reasons.append(f"{where}: returned a tensor, expected non-tensor value {expected!r}")
            else:
                try:
                    same = bool(expected == got)
                except Exception:
                    same = expected is got
                if not same:
                    passed = False
                    reasons.append(f"{where}: {got!r}, expected {expected!r}")
            continue
        if not isinstance(got, torch.Tensor):
            passed = False
            reasons.append(f"{where}: {type(got).__name__}, expected a tensor")
            continue
        if native_items is not None and where not in native_map:
            passed = False
            reasons.append(f"{where}: missing same-precision reference output")
            continue
        native_item = native_map.get(where)
        verdict = compare_tensor(expected, got, where, non_compute=non_compute,
                                 native=native_item if isinstance(native_item, torch.Tensor) else None)
        evidence = evidence or verdict.evidence
        if not verdict.passed:
            passed = False
        if verdict.reason:
            reasons.append(verdict.reason)
    return Outcome(passed, evidence, reasons)
