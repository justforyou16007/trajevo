#!/usr/bin/env python3
"""Does the delivered kernel compute what the reference computes?

The gate follows CANN Bench (arXiv:2607.20518 §3): a relative error per element, bounded in its
mean and in its maximum.

    e_i = |cand_i - ref_i| / (|ref_i| + 1e-7)
    passes  <=>  mean(e) < tau   and   max(e) < 10 * tau

    tau:  FP16 2**-10    BF16 2**-7    FP32 2**-13

A mean bound alone would let a few elements be arbitrarily wrong; a maximum bound alone would
reject a kernel whose accumulation order differs. Both together say what a correct kernel does:
close everywhere, and closest on average.

`non_compute` operators (data movement, cast, copy) must match bit for bit instead: an operator
that only moves or reinterprets bits has no rounding to forgive.

The reference runs on the NPU at the output's own dtype, like the candidate. What is being asked is
whether this kernel computes what the framework's kernel computes, on the same hardware, in the
same precision — so both sides round the same way, and a difference is the kernel's own.

That also makes extreme inputs safe to judge on. Both sides see the same tensor, so an infinity or
a value at the dtype's boundary cannot fail a correct kernel: whatever the reference makes of it is
the expected answer. What such an input can do is expose a kernel that only works in the middle of
the range.

Standard library and torch only; it runs in the verifier's environment.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import torch

# Mean relative error a dtype may have; the maximum may be ten times it (CANN Bench v2 Appendix A).
TOLERANCE: dict[object, float] = {
    torch.float16: 2.0 ** -10,
    torch.bfloat16: 2.0 ** -7,
    torch.float32: 2.0 ** -13,
    torch.float64: 2.0 ** -13,
}
# CANN Bench v2 activates FP8 E4M3FN and E5M2 rows when available in PyTorch.
for _fp8_name, _fp8_tol in (
    ("float8_e4m3fn", 2.0 ** -3),
    ("float8_e4m3fnuz", 2.0 ** -3),
    ("float8_e5m2", 2.0 ** -2),
    ("float8_e5m2fnuz", 2.0 ** -2),
):
    _dt = getattr(torch, _fp8_name, None)
    if _dt is not None:
        TOLERANCE[_dt] = _fp8_tol

# CANN Bench v2 packed FP4 tensor dtypes verified as exact uint8 bytes and shape.
PACKED_FP4_DTYPES: frozenset[object] = frozenset(
    dt for name in ("float4_e2m1fn_x2", "float4_e1m2fn_x2")
    if (dt := getattr(torch, name, None)) is not None
)

# Zero-cost small-value protection (aligned with CANN Bench v2 Appendix A small-value bounds):
# when |ref| < small_threshold and |cand - ref| <= error_bound, treat element error as 0 so
# near-zero elements are not spuriously rejected by relative-error division while still running
# NPU same-precision reference (zero extra CPU FP64 cost).
SMALL_VALUE_GUARD: dict[object, tuple[float, float]] = {
    torch.float16: (2.0 ** -11, 2.0 ** -16),
    torch.bfloat16: (2.0 ** -8, 2.0 ** -16),
    torch.float32: (2.0 ** -14, 2.0 ** -30),
    torch.float64: (2.0 ** -14, 2.0 ** -30),
}
for _fp8_name, _guard in (
    ("float8_e4m3fn", (2.0 ** -4, 2.0 ** -6)),
    ("float8_e4m3fnuz", (2.0 ** -4, 2.0 ** -6)),
    ("float8_e5m2", (2.0 ** -3, 2.0 ** -5)),
    ("float8_e5m2fnuz", (2.0 ** -3, 2.0 ** -5)),
):
    _dt = getattr(torch, _fp8_name, None)
    if _dt is not None:
        SMALL_VALUE_GUARD[_dt] = _guard

DEFAULT_TOLERANCE = 2.0 ** -13
# The denominator's floor, so that a reference of exactly zero does not divide by it.
EPSILON = 1e-7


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


def tolerance(dtype: torch.dtype) -> float:
    return TOLERANCE.get(dtype, DEFAULT_TOLERANCE)


def non_finite(reference: torch.Tensor, candidate: torch.Tensor) -> str | None:
    """Why the two disagree about what is not a number, or None.

    NaN and infinity are part of the answer, not an excuse to stop looking: they have to arrive in
    the same places. A sign that differs is a wrong answer outright. Same-signed infinities are then
    left out of the arithmetic, because subtracting one from the other is not a measure of anything.
    """
    reference_nan, candidate_nan = torch.isnan(reference), torch.isnan(candidate)
    if not torch.equal(reference_nan, candidate_nan):
        return (f"NaN in different places: reference has {int(reference_nan.sum())}, "
                f"this kernel {int(candidate_nan.sum())}, of {reference.numel()}")
    reference_inf, candidate_inf = torch.isinf(reference), torch.isinf(candidate)
    if not torch.equal(reference_inf, candidate_inf):
        return (f"infinities in different places: reference has {int(reference_inf.sum())}, "
                f"this kernel {int(candidate_inf.sum())}")
    if bool(reference_inf.any()) and not torch.equal(torch.sign(reference[reference_inf]),
                                                     torch.sign(candidate[candidate_inf])):
        return "an infinity with the wrong sign"
    return None


def compare_floats(reference: torch.Tensor, candidate: torch.Tensor, where: str) -> Verdict:
    if problem := non_finite(reference, candidate):
        return Verdict(False, reason=f"{where}: {problem}")
    finite = torch.isfinite(reference) & torch.isfinite(candidate)
    counted = int(finite.sum())
    if counted == 0:
        # Every element was NaN or an infinity, and they agreed. That is consistency, not evidence
        # that the arithmetic in between is right.
        return Verdict(True, evidence=False,
                       reason=f"{where}: nothing finite to compare ({reference.numel()} elements)")
    left = reference[finite].to(torch.float32)
    right = candidate[finite].to(torch.float32)
    abs_diff = (right - left).abs()
    error = abs_diff / (left.abs() + EPSILON)
    # Zero-cost small-value guard: near-zero elements whose absolute error stays within the
    # CANN Bench v2 small-value error bound do not trigger false MARE rejections.
    guard = SMALL_VALUE_GUARD.get(reference.dtype)
    if guard is not None:
        small_thresh, err_bound = guard
        within_small = (left.abs() < small_thresh) & (abs_diff <= err_bound)
        if bool(within_small.any()):
            error = torch.where(within_small, torch.zeros_like(error), error)
    mean_error, max_error = float(error.mean()), float(error.max())
    limit = tolerance(reference.dtype)
    if not math.isfinite(mean_error) or not math.isfinite(max_error):
        return Verdict(False, reason=f"{where}: the error itself is not a number")
    if mean_error >= limit or max_error >= 10 * limit:
        return Verdict(False, mean_error=mean_error, max_error=max_error,
                       reason=(f"{where}: mean relative error {mean_error:.3e} (limit {limit:.3e}), "
                               f"largest {max_error:.3e} (limit {10 * limit:.3e})"))
    return Verdict(True, mean_error=mean_error, max_error=max_error)


def compare_bit_exact(reference: torch.Tensor, candidate: torch.Tensor, where: str) -> Verdict:
    """Bit-for-bit equality across any dtype, including floating-point NaN/Inf patterns and
    packed FP4 tensors viewed as uint8 bytes."""
    if reference.dtype in PACKED_FP4_DTYPES:
        left_b = reference.contiguous().view(torch.uint8)
        right_b = candidate.contiguous().view(torch.uint8)
        if torch.equal(left_b, right_b):
            return Verdict(True)
        wrong = int((left_b != right_b).sum())
        return Verdict(False, reason=f"{where}: {wrong} of {left_b.numel()} packed FP4 bytes differ")
    if reference.is_floating_point() or reference.is_complex():
        if problem := non_finite(reference, candidate):
            return Verdict(False, reason=f"{where}: {problem}")
        finite = torch.isfinite(reference) & torch.isfinite(candidate)
        if int(finite.sum()) == 0:
            return Verdict(True, evidence=False,
                           reason=f"{where}: nothing finite to compare ({reference.numel()} elements)")
        left = reference[finite].view(bytes_view_dtype(reference.element_size()))
        right = candidate[finite].view(bytes_view_dtype(candidate.element_size()))
        if torch.equal(left, right):
            return Verdict(True)
        wrong = int((left != right).sum())
        return Verdict(False, reason=f"{where}: {wrong} of {int(finite.sum())} elements differ in bits")
    if torch.equal(reference, candidate):
        return Verdict(True)
    wrong = int((reference != candidate).sum())
    return Verdict(False, reason=f"{where}: {wrong} of {reference.numel()} elements differ")


def bytes_view_dtype(element_size: int) -> torch.dtype:
    return {1: torch.uint8, 2: torch.int16, 4: torch.int32, 8: torch.int64}[element_size]


def compare_tensor(reference: torch.Tensor, candidate: torch.Tensor, where: str,
                   non_compute: bool = False) -> Verdict:
    """One output tensor. Shape, strict `torch.Tensor` type, and exact dtype come first: an output
    of the wrong shape, subclass proxy, or upcast dtype is rejected immediately."""
    if type(candidate) is not torch.Tensor:
        return Verdict(False, reason=f"{where}: returned {type(candidate).__name__}, must be exact torch.Tensor")
    if reference.shape != candidate.shape:
        return Verdict(False, reason=f"{where}: shape {tuple(candidate.shape)}, expected {tuple(reference.shape)}")
    if reference.dtype != candidate.dtype:
        return Verdict(False, reason=f"{where}: dtype {candidate.dtype}, expected {reference.dtype} (strict dtype contract)")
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
        # Real and imaginary parts, side by side: one bound over both.
        return compare_floats(torch.view_as_real(left), torch.view_as_real(right), where)
    if left.dtype == torch.bool or not left.is_floating_point():
        return compare_bit_exact(left, right, where)
    return compare_floats(left, right, where)


def flatten(value, where: str = "output") -> list[tuple[str, object]]:
    """Every tensor an output holds, named by where it sits in it."""
    if isinstance(value, torch.Tensor):
        return [(where, value)]
    if isinstance(value, (list, tuple)):
        return [item for index, part in enumerate(value) for item in flatten(part, f"{where}[{index}]")]
    if isinstance(value, dict):
        return [item for key, part in sorted(value.items()) for item in flatten(part, f"{where}[{key!r}]")]
    return [(where, value)]


def compare(reference, candidate, non_compute: bool = False) -> Outcome:
    """What one case found. A case is evidence only if something in it was actually compared."""
    left, right = flatten(reference), flatten(candidate)
    if len(left) != len(right):
        return Outcome(False, True, [f"the kernel returned {len(right)} outputs, expected {len(left)}"])
    passed, evidence, reasons = True, False, []
    for (where, expected), (_, got) in zip(left, right):
        if not isinstance(expected, torch.Tensor):
            if expected != got:
                passed = False
                reasons.append(f"{where}: {got!r}, expected {expected!r}")
            continue
        if not isinstance(got, torch.Tensor):
            passed = False
            reasons.append(f"{where}: {type(got).__name__}, expected a tensor")
            continue
        verdict = compare_tensor(expected, got, where, non_compute=non_compute)
        evidence = evidence or verdict.evidence
        if not verdict.passed:
            passed = False
        if verdict.reason:
            reasons.append(verdict.reason)
    return Outcome(passed, evidence, reasons)
