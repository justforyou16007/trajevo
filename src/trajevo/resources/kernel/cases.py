#!/usr/bin/env python3
"""Materialise the prepared test suite for an operator, and drop cases the reference cannot run.

The suite itself (`prepared_cases.json`) is constructed once during task preparation, following
CANN Bench (arXiv:2607.20518 §2), and bound to the operator in the project store so every future
import or run reuses the exact same test definitions without regenerating them. The agent never
receives either the benchmark's `.json` or `prepared_cases.json`.

At verification time, this module reads `prepared_cases.json`:

1. For each prepared case entry, it sets a deterministic RNG seed derived from the operator name
   and the case index, runs `get_input_groups()` on the underlying seed case row, and applies the
   entry's `trajevo_range` value-distribution rule (symmetric small/medium/large, asymmetric, zero,
   dtype boundary, or ±Inf/NaN at the head and tail of the flattened tensor) to every movable
   floating tensor whose range is not constrained by operator preconditions.
2. Each materialised case is run through the reference model on the NPU before the candidate is
   judged on it. A case the reference itself fails on says nothing about the candidate kernel and
   is dropped with its reason recorded.

Standard library and torch only; runs in the verifier's environment.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import torch

# Value distributions from CANN Bench (arXiv:2607.20518 §2 / Table 3).
RANGES: dict[str, tuple[float, float] | None] = {
    "default": None,                # keep the distribution get_input_groups() produced
    "symmetric_small": (-1.0, 1.0),
    "symmetric_medium": (-10.0, 10.0),
    "symmetric_large": (-1000.0, 1000.0),
    "asymmetric": (-1.0, 2.0),
    "zero": (0.0, 0.0),
    "type_boundary": None,          # the dtype's own largest finite value
    "special_values": None,         # ±Inf and NaN at the head and tail of the flattened tensor
}
# Largest finite values per floating dtype, for `type_boundary`.
BOUNDARY = {torch.float16: 65504.0, torch.bfloat16: 3.3895e38, torch.float32: 3.4028235e38}


@dataclass
class Case:
    """One materialised set of inputs, ready to run."""
    index: int
    inputs: list
    init_inputs: list
    origin: str
    note: str = ""


@dataclass
class Usable:
    """The cases the reference succeeded on, and what was dropped."""
    cases: list[Case] = field(default_factory=list)
    dropped: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.cases)


def seed_of(operator: str, index: int) -> int:
    """Deterministic seed bound to the operator and case index, so the same operator's prepared
    suite produces the exact same tensors across runs and revisions."""
    digest = hashlib.sha256(f"{operator}:{index}".encode()).digest()
    return int.from_bytes(digest[:8], "big") % (2 ** 31)


def movable(value) -> bool:
    """Only non-empty floating tensors have their values moved. Integer tensors are indices,
    counts or quantised payloads whose preconditions a rescale would break."""
    return isinstance(value, torch.Tensor) and value.is_floating_point() and value.numel() > 0


def declares_range(spec: object) -> bool:
    """Whether a tensor's spec constrains its value domain."""
    if isinstance(spec, dict):
        return "range" in spec or "range_values" in spec
    return False


def rescale(tensor: torch.Tensor, low: float, high: float, generator: torch.Generator) -> torch.Tensor:
    if low == high:
        return torch.full_like(tensor, low)
    spread = torch.rand(tensor.shape, generator=generator, dtype=torch.float32, device="cpu")
    return (spread * (high - low) + low).to(tensor.dtype)


def at_boundary(tensor: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    """Values near ±max_finite of the tensor's dtype."""
    edge = BOUNDARY.get(tensor.dtype, 3.4028235e38)
    signs = torch.where(torch.rand(tensor.shape, generator=generator, device="cpu") < 0.5, -1.0, 1.0)
    scale = torch.rand(tensor.shape, generator=generator, dtype=torch.float32, device="cpu") * 0.1 + 0.9
    return (signs * scale * edge).to(tensor.dtype)


def with_special_values(tensor: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    """±Inf and NaN placed at the head and tail of the flattened tensor, ordinary values between,
    as CANN Bench places them so first-tile and tail-tile handling are both exercised."""
    moved = rescale(tensor, -10.0, 10.0, generator).reshape(-1)
    if moved.numel() == 0:
        return moved.reshape(tensor.shape)
    specials = [float("inf"), float("-inf"), float("nan")]
    for offset, value in enumerate(specials):
        if offset < moved.numel():
            moved[offset] = value
        tail = moved.numel() - 1 - offset
        if tail > offset:
            moved[tail] = value
    return moved.reshape(tensor.shape)


def move(value, origin: str, generator: torch.Generator):
    if origin == "default" or not movable(value):
        return value
    if origin == "type_boundary":
        return at_boundary(value, generator)
    if origin == "special_values":
        return with_special_values(value, generator)
    low, high = RANGES.get(origin) or (-1.0, 1.0)
    return rescale(value, low, high, generator)


def apply_range(value, spec: object, origin: str, generator: torch.Generator):
    """Apply `origin` to movable floating tensors inside `value` (including tuple/list containers
    some operators wrap their forward arguments in)."""
    if declares_range(spec):
        return value
    if isinstance(value, torch.Tensor):
        return move(value, origin, generator)
    if isinstance(value, tuple):
        return tuple(apply_range(item, None, origin, generator) for item in value)
    if isinstance(value, list):
        return [apply_range(item, None, origin, generator) for item in value]
    return value


def vary(inputs: list, specs: list | None, origin: str, generator: torch.Generator) -> list:
    if origin == "default":
        return inputs
    varied = []
    for position, value in enumerate(inputs):
        spec = specs[position] if specs and position < len(specs) else None
        varied.append(apply_range(value, spec, origin, generator))
    return varied


def specs_of(entry: object) -> list | None:
    if isinstance(entry, dict) and isinstance(entry.get("inputs"), list):
        return entry["inputs"]
    return None


def clone(value):
    """Deep-clone tensors inside nested lists/tuples/dicts so in-place operators cannot corrupt
    subsequent runs or alter what the candidate sees relative to the reference."""
    if isinstance(value, torch.Tensor):
        return value.clone()
    if isinstance(value, list):
        return [clone(item) for item in value]
    if isinstance(value, tuple):
        return tuple(clone(item) for item in value)
    if isinstance(value, dict):
        return {key: clone(item) for key, item in value.items()}
    return value


def on(value, device):
    """Move every tensor inside nested lists/tuples/dicts onto `device`."""
    if isinstance(value, torch.Tensor):
        return value.to(device)
    if isinstance(value, list):
        return [on(item, device) for item in value]
    if isinstance(value, tuple):
        return tuple(on(item, device) for item in value)
    if isinstance(value, dict):
        return {key: on(item, device) for key, item in value.items()}
    return value


def per_case_inits(raw_init: list, count: int) -> list[list]:
    """Normalise `get_init_inputs()` across both benchmark conventions:
    either a single `init_args` list shared by all cases, or one `init_args` list per case
    (as CANN level1–3 return when `len(raw_init) == count` and every item is a list)."""
    if not raw_init:
        return [[] for _ in range(count)]
    if len(raw_init) == count and all(isinstance(item, list) for item in raw_init):
        return raw_init
    return [list(raw_init) for _ in range(count)]


def wanted_cases(input_groups: list, init_groups: list[list], prepared_entries: list[dict] | None,
                 operator: str) -> list[Case]:
    """Turn the input groups and prepared metadata into concrete cases."""
    inits = per_case_inits(init_groups, len(input_groups))
    wanted = []
    for index, (inputs, init_args) in enumerate(zip(input_groups, inits)):
        entry = prepared_entries[index] if prepared_entries and index < len(prepared_entries) else {}
        origin = entry.get("trajevo_range", "default") if isinstance(entry, dict) else "default"
        note = entry.get("trajevo_note", f"case {index} ({origin})") if isinstance(entry, dict) else f"case {index}"
        generator = torch.Generator(device="cpu").manual_seed(seed_of(operator, index))
        specs = specs_of(entry)
        moved = vary(clone(inputs), specs, origin, generator)
        wanted.append(Case(index=index, inputs=moved, init_inputs=init_args, origin=origin, note=note))
    return wanted


def build(reference_cls, input_groups: list, init_groups: list, prepared_entries: list[dict] | None,
          operator: str, device) -> Usable:
    """Validate every prepared case against the reference model on `device` before judging."""
    usable = Usable()
    shared_model = None
    for case in wanted_cases(input_groups, init_groups, prepared_entries, operator):
        try:
            # Reference models of gradient operators compute their golden via autograd inside
            # forward(); keep grad enabled while validating that the reference can run.
            with torch.enable_grad():
                if case.init_inputs:
                    ref_model = reference_cls(*on(clone(case.init_inputs), device)).to(device).eval()
                else:
                    if shared_model is None:
                        shared_model = reference_cls().to(device).eval()
                    ref_model = shared_model
                ref_model(*on(clone(case.inputs), device))
        except Exception as exc:
            usable.dropped.append(f"{case.note}: reference failed ({type(exc).__name__}: {exc})")
            continue
        usable.cases.append(case)
    return usable
