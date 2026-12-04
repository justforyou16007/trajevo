#!/usr/bin/env python3
"""Expand base operator test cases following CANN Bench (arXiv:2607.20518 §2 / Table 3).

Synchronized with TrajEvo's task-preparation suite builder (`production/kernel_cases.py`) so both
task preparation (`出题阶段`) and solver self-testing (`生成环境`) generate test suites under the
exact same structural rules:

1. Preserve operator preconditions on base rows (`default` distribution).
2. When tensor shapes are unconstrained single-shape tensors and <50% of non-empty non-scalar rows
   are unaligned to a 512-byte innermost row, synthesise prime-dimensioned cases (`1009`, `1021`,
   `1537`, `4097`, `1000003`) across observed ranks so >=50% of cases stress tail tiles.
3. Duplicate representative floating-point cases across CANN Bench's seven value distributions:
   `symmetric_small` (`[-1, 1]`), `symmetric_medium` (`[-10, 10]`), `symmetric_large`
   (`[-1000, 1000]`), `asymmetric` (`[-1, 2]`), `zero`, `type_boundary` (`0.9..1.0 * ±max_finite`),
   and `special_values` (`±Inf` and `NaN` placed at the head and tail of the flattened tensor).
4. Deduplicate `(total_elements, attr_signature, value_range, shapes_signature)` and optionally emit
   a self-contained Python loader block (`get_input_groups()` / `get_init_inputs()`) that appends
   cleanly to `{output_dir}/model.py` without touching `class Model`.

Pure Python standard library; runnable in both host producer sessions and NPU solver sandboxes.
"""
from __future__ import annotations

import argparse
import copy
import json
import math
from pathlib import Path

ALIGNMENT_BYTES = 512
PRIME_SHAPES_BY_RANK: dict[int, tuple[list[int], ...]] = {
    1: ([1009], [4097], [1000003]),
    2: ([37, 1021], [67, 1537]),
    3: ([7, 19, 1009],),
    4: ([3, 5, 11, 1021],),
    5: ([2, 3, 5, 7, 1009],),
}
# CANN Bench §2 input scale regimes (total input elements):
# - small:  < 10^7 (on-chip buffer / tiling & launch overhead)
# - medium: 10^7 .. < 10^8 (typical production shapes)
# - large:  >= 10^8 (off-chip bandwidth / multi-iteration UB loop / int64 offset stress)
SCALE_MEDIUM_MIN = 10_000_000
SCALE_LARGE_MIN = 100_000_000
MEDIUM_PRIME_SHAPES_BY_RANK: dict[int, list[int]] = {
    1: [16_000_057],
    2: [4099, 4097],
    3: [16, 1021, 1009],
    4: [4, 4, 1021, 1009],
    5: [2, 2, 4, 1021, 1009],
}
ELEMENT_BYTES: dict[str, int] = {
    "bool": 1, "int8": 1, "uint8": 1,
    "float16": 2, "fp16": 2, "bfloat16": 2, "bf16": 2, "int16": 2,
    "float32": 4, "fp32": 4, "int32": 4,
    "float64": 8, "fp64": 8, "int64": 8, "complex64": 8,
    "complex128": 16,
}
FLOAT_DTYPES = {"float16", "fp16", "bfloat16", "bf16", "float32", "fp32", "float64", "fp64"}
VALUE_RANGES = (
    "symmetric_small",
    "symmetric_medium",
    "symmetric_large",
    "asymmetric",
    "zero",
    "type_boundary",
    "special_values",
)


def _tensor_specs(row: dict) -> list[dict]:
    if isinstance(row.get("inputs"), list):
        return [
            inp for inp in row["inputs"]
            if isinstance(inp, dict) and inp.get("type") == "tensor" and isinstance(inp.get("shape"), list)
        ]
    return []


def _attr_signature(row: dict) -> str:
    if isinstance(row.get("inputs"), list):
        attrs = [
            {k: v for k, v in inp.items() if k in ("name", "dtype", "value")}
            for inp in row["inputs"]
            if isinstance(inp, dict) and inp.get("type") != "tensor"
        ]
        return json.dumps(attrs, sort_keys=True, ensure_ascii=False)
    filtered = {k: v for k, v in row.items() if k not in ("case_id", "trajevo_range", "trajevo_note", "tags")}
    return json.dumps(filtered, sort_keys=True, ensure_ascii=False)


def _shapes_signature(row: dict) -> tuple[int, str]:
    specs = _tensor_specs(row)
    if specs:
        total = sum((math.prod(s["shape"]) if s["shape"] else 1) for s in specs)
        sig = json.dumps([(s.get("dtype"), s.get("shape")) for s in specs])
        return total, sig
    shapes = {k: row[k] for k in sorted(row) if "shape" in k or k == "dtype"}
    return -1, json.dumps(shapes, sort_keys=True)


def _is_unaligned_512b(row: dict) -> bool | None:
    specs = _tensor_specs(row)
    checked = False
    for spec in specs:
        shape = spec["shape"]
        if not shape or any(dim == 0 for dim in shape):
            continue
        checked = True
        eb = ELEMENT_BYTES.get(str(spec.get("dtype", "float32")), 4)
        if (shape[-1] * eb) % ALIGNMENT_BYTES != 0:
            return True
    return False if checked else None


def _has_free_single_shape(rows: list[dict]) -> bool:
    if not rows or not all(isinstance(r.get("inputs"), list) for r in rows):
        return False
    found_tensor = False
    for row in rows:
        shapes = set()
        for inp in row["inputs"]:
            if not isinstance(inp, dict):
                return False
            if inp.get("type") == "tensor":
                shape = inp.get("shape")
                if shape is None:
                    continue
                if not isinstance(shape, list) or "range" in inp or "range_values" in inp:
                    return False
                found_tensor = True
                shapes.add(tuple(shape))
            elif isinstance(inp.get("value"), (list, tuple, dict)):
                return False
        if len(shapes) > 1:
            return False
    return found_tensor


def _has_movable_float(row: dict) -> bool:
    specs = _tensor_specs(row)
    if specs:
        return any(
            str(s.get("dtype", "")) in FLOAT_DTYPES
            and s["shape"] is not None
            and all(dim > 0 for dim in s["shape"])
            and "range" not in s
            and "range_values" not in s
            for s in specs
        )
    return str(row.get("dtype", "")).strip().lower() in FLOAT_DTYPES


def _total_elements(row: dict) -> int:
    specs = _tensor_specs(row)
    if not specs:
        return 0
    return sum((math.prod(s["shape"]) if s["shape"] else 1) for s in specs)


def _scale_band(total_elems: int) -> str:
    if total_elems >= SCALE_LARGE_MIN:
        return "large"
    if total_elems >= SCALE_MEDIUM_MIN:
        return "medium"
    return "small"


def suite_stats(rows: list[dict]) -> dict:
    """Summarize 512B unaligned ratio and small/medium/large scale distribution."""
    flags = [f for f in (_is_unaligned_512b(r) for r in rows) if f is not None]
    unaligned = sum(1 for f in flags if f)
    checked = len(flags)
    ratio = (unaligned / checked) if checked else 0.0
    bands = {"small": 0, "medium": 0, "large": 0}
    for r in rows:
        elems = _total_elements(r)
        if elems > 0:
            bands[_scale_band(elems)] += 1
    return {
        "total_cases": len(rows),
        "checked_non_empty": checked,
        "unaligned_512b": unaligned,
        "unaligned_ratio": ratio,
        "scale_bands": bands,
    }


def _row_dim_attr(row: dict) -> int | None:
    for inp in row.get("inputs") or ():
        if isinstance(inp, dict) and inp.get("type") != "tensor":
            if str(inp.get("name", "")).lower() in ("dim", "axis"):
                val = inp.get("value")
                if isinstance(val, int) and not isinstance(val, bool):
                    return val
    return None


def _chunk_divisor_from_model(model_path: Path | None) -> int:
    if model_path is None or not model_path.is_file():
        return 1
    import ast
    try:
        tree = ast.parse(model_path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return 1
    divisors: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if name == "chunk":
                arg = None
                if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "torch":
                    if len(node.args) >= 2:
                        arg = node.args[1]
                elif node.args:
                    arg = node.args[0]
                for kw in node.keywords:
                    if kw.arg == "chunks":
                        arg = kw.value
                if isinstance(arg, ast.Constant) and isinstance(arg.value, int) and arg.value > 1:
                    divisors.append(arg.value)
    return math.lcm(*divisors) if divisors else 1


def _adjust_shape(shape: list[int], row: dict, divisor: int) -> list[int]:
    if divisor <= 1 or not shape:
        return list(shape)
    specs = _tensor_specs(row)
    eb = ELEMENT_BYTES.get(str(specs[0].get("dtype", "float32")), 4) if specs else 4
    out = list(shape)
    dim = _row_dim_attr(row)
    axis = (dim if dim >= 0 else len(out) + dim) if (dim is not None and -len(out) <= dim < len(out)) else len(out) - 1
    val = out[axis]
    rem = val % divisor
    cand = val if rem == 0 else val + (divisor - rem)
    while (cand * eb) % ALIGNMENT_BYTES == 0:
        cand += divisor
    out[axis] = cand
    return out


def expand_rows(
    base_rows: list[dict],
    *,
    include_special_values: bool = True,
    include_medium_scale: bool = True,
    chunk_divisor: int = 1,
) -> list[dict]:
    rows = [copy.deepcopy(r) for r in base_rows]
    for r in rows:
        r.setdefault("trajevo_range", "default")

    if _has_free_single_shape(rows):
        flags = [f for f in (_is_unaligned_512b(r) for r in rows) if f is not None]
        unaligned = sum(1 for f in flags if f)
        total = len(flags)
        needed = max(2, math.ceil((total - 2 * unaligned) + 1) if total and unaligned * 2 < total else 2)
        templates = [
            r for r in rows
            if _tensor_specs(r) and all(all(d > 0 for d in s["shape"]) for s in _tensor_specs(r))
        ] or rows[:1]
        dim_sizes = []
        for r in rows:
            d_attr = _row_dim_attr(r)
            for s in _tensor_specs(r):
                sh = s["shape"]
                if sh and all(x > 0 for x in sh) and d_attr is not None and -len(sh) <= d_attr < len(sh):
                    dim_sizes.append(sh[d_attr])
        even_dim = bool(dim_sizes) and len(rows) >= 2 and all(x % 2 == 0 for x in dim_sizes)
        eff_divisor = math.lcm(chunk_divisor, 2 if even_dim else 1)

        observed_ranks = sorted({len(s["shape"]) for r in rows for s in _tensor_specs(r) if len(s["shape"]) >= 1})
        ranks = [rk for rk in observed_ranks if rk in PRIME_SHAPES_BY_RANK] or [1, 2]
        # Round-robin across observed ranks so every observed rank (e.g. 1D and 5D) gets at least one
        # prime unaligned shape before repeating earlier ranks.
        candidates: list[list[int]] = []
        max_per_rank = max(len(PRIME_SHAPES_BY_RANK[rk]) for rk in ranks)
        for slot in range(max_per_rank):
            for rk in ranks:
                if slot < len(PRIME_SHAPES_BY_RANK[rk]):
                    candidates.append(PRIME_SHAPES_BY_RANK[rk][slot])
        needed = max(needed, len(ranks))
        for idx in range(needed):
            tpl = copy.deepcopy(templates[idx % len(templates)])
            d_attr = _row_dim_attr(tpl)
            pool = [c for c in candidates if d_attr is None or -len(c) <= d_attr < len(c)] or candidates
            shape = _adjust_shape(list(pool[idx % len(pool)]), tpl, eff_divisor)
            for inp in tpl["inputs"]:
                if isinstance(inp, dict) and inp.get("type") == "tensor" and isinstance(inp.get("shape"), list):
                    inp["shape"] = list(shape)
            tpl["trajevo_range"] = "default"
            tpl["trajevo_note"] = f"prime unaligned shape {shape}"
            rows.append(tpl)

        # Ensure at least one medium-scale (>= 10^7 elements) unaligned case when none exists yet
        if include_medium_scale and templates and not any(_total_elements(r) >= SCALE_MEDIUM_MIN for r in rows):
            med_tpl = copy.deepcopy(templates[0])
            d_attr = _row_dim_attr(med_tpl)
            valid_ranks = [rk for rk in ranks if rk in MEDIUM_PRIME_SHAPES_BY_RANK and (d_attr is None or -rk <= d_attr < rk)]
            med_rank = valid_ranks[0] if valid_ranks else 1
            med_shape = _adjust_shape(list(MEDIUM_PRIME_SHAPES_BY_RANK[med_rank]), med_tpl, eff_divisor)
            for inp in med_tpl["inputs"]:
                if isinstance(inp, dict) and inp.get("type") == "tensor" and isinstance(inp.get("shape"), list):
                    inp["shape"] = list(med_shape)
            med_tpl["trajevo_range"] = "default"
            med_tpl["trajevo_note"] = f"medium-scale prime unaligned shape {med_shape}"
            rows.append(med_tpl)

    seen_dtypes: set[str] = set()
    # Prefer unaligned rows with >= 8 elements so value-range expansion simultaneously stresses
    # unaligned tail tiles (e.g. ±Inf/NaN at tail) and keeps the >= 50% 512B unaligned ratio.
    ordered = sorted(
        enumerate(rows),
        key=lambda pair: (
            0 if _is_unaligned_512b(pair[1]) else 1,
            0 if any(math.prod(s["shape"]) >= 8 for s in _tensor_specs(pair[1]) if s["shape"]) else 1,
            pair[0],
        ),
    )
    active_ranges = VALUE_RANGES if include_special_values else tuple(r for r in VALUE_RANGES if r != "special_values")
    for _, rep in ordered:
        if not _has_movable_float(rep):
            continue
        specs = _tensor_specs(rep)
        dtype = str(specs[0].get("dtype")) if specs else str(rep.get("dtype", "float"))
        if dtype in seen_dtypes:
            continue
        seen_dtypes.add(dtype)
        for vrange in active_ranges:
            dup = copy.deepcopy(rep)
            dup["trajevo_range"] = vrange
            dup["trajevo_note"] = f"CANN Bench value range: {vrange}"
            rows.append(dup)

    deduped: list[dict] = []
    seen_keys: set[tuple[int, str, str, str]] = set()
    for row in rows:
        total_elems, shapes_sig = _shapes_signature(row)
        vrange = str(row.get("trajevo_range", "default"))
        key = (total_elems, _attr_signature(row), vrange, shapes_sig)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        row["case_id"] = len(deduped)
        deduped.append(row)
    return deduped


LOADER_SNIPPET = '''
# --- Auto-generated self-test loader (synchronized with CANN Bench case distributions) ---
def _build_self_test_value(spec, vrange, gen):
    import json as _json, pathlib as _pathlib, torch as _torch
    dtype_map = {
        "float16": _torch.float16, "fp16": _torch.float16,
        "bfloat16": _torch.bfloat16, "bf16": _torch.bfloat16,
        "float32": _torch.float32, "fp32": _torch.float32,
        "float64": _torch.float64, "fp64": _torch.float64,
        "int8": _torch.int8, "uint8": _torch.uint8, "int16": _torch.int16,
        "int32": _torch.int32, "int64": _torch.int64, "bool": _torch.bool,
    }
    if spec.get("type") != "tensor":
        return spec.get("value")
    shape = spec.get("shape")
    if shape is None:
        return None
    dt = dtype_map.get(str(spec.get("dtype", "float32")).lower(), _torch.float32)
    if "value" in spec:
        return _torch.tensor(spec["value"], dtype=dt)
    if dt == _torch.bool:
        return (_torch.rand(shape, generator=gen) > 0.5)
    if not dt.is_floating_point:
        lo, hi = spec.get("range", [-8, 8])
        return _torch.randint(int(lo), int(hi) + 1, shape, generator=gen, dtype=dt)
    if "range" in spec:
        lo, hi = float(spec["range"][0]), float(spec["range"][1])
        return (_torch.rand(shape, generator=gen, dtype=_torch.float32) * (hi - lo) + lo).to(dt)
    ranges = {
        "default": (-1.0, 1.0),
        "symmetric_small": (-1.0, 1.0),
        "symmetric_medium": (-10.0, 10.0),
        "symmetric_large": (-1000.0, 1000.0),
        "asymmetric": (-1.0, 2.0),
        "zero": (0.0, 0.0),
    }
    if vrange == "type_boundary" and all(d > 0 for d in shape):
        edge = {_torch.float16: 65504.0, _torch.bfloat16: 3.3895e38}.get(dt, 3.4028235e38)
        signs = _torch.where(_torch.rand(shape, generator=gen) < 0.5, -1.0, 1.0)
        scale = _torch.rand(shape, generator=gen, dtype=_torch.float32) * 0.1 + 0.9
        return (signs * scale * edge).to(dt)
    if vrange == "special_values" and all(d > 0 for d in shape):
        flat = (_torch.rand(shape, generator=gen, dtype=_torch.float32) * 20.0 - 10.0).reshape(-1)
        for off, val in enumerate((float("inf"), float("-inf"), float("nan"))):
            if off < flat.numel():
                flat[off] = val
            tail = flat.numel() - 1 - off
            if tail > off:
                flat[tail] = val
        return flat.reshape(shape).to(dt)
    lo, hi = ranges.get(vrange, (-1.0, 1.0))
    if lo == hi:
        return _torch.full(shape, lo, dtype=dt)
    return (_torch.rand(shape, generator=gen, dtype=_torch.float32) * (hi - lo) + lo).to(dt)


def get_input_groups():
    import hashlib as _hashlib, json as _json, pathlib as _pathlib, torch as _torch
    here = _pathlib.Path(__file__).resolve().parent / "self_test_cases.jsonl"
    groups = []
    for idx, line in enumerate(here.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        row = _json.loads(line)
        seed = int.from_bytes(_hashlib.sha256(f"self:{idx}".encode()).digest()[:8], "big") % (2 ** 31)
        gen = _torch.Generator(device="cpu").manual_seed(seed)
        vrange = str(row.get("trajevo_range", "default"))
        groups.append([_build_self_test_value(inp, vrange, gen) for inp in row.get("inputs", [])])
    return groups


def get_init_inputs():
    import json as _json, pathlib as _pathlib
    here = _pathlib.Path(__file__).resolve().parent / "self_test_cases.jsonl"
    for line in here.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = _json.loads(line)
            return list(row.get("init_inputs", []))
    return []
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input_jsonl", type=Path, help="Base JSONL case file (`{\"inputs\": [...]}` per line)")
    parser.add_argument("-o", "--output", type=Path, required=True, help="Expanded JSONL output path")
    parser.add_argument("--no-special-values", action="store_true",
                        help="Skip ±Inf/NaN special_values expansion when the operator forbids non-finite inputs")
    parser.add_argument("--no-medium-scale", action="store_true",
                        help="Skip auto-synthesising a >=10^7-element medium-scale unaligned case")
    parser.add_argument("--model", type=Path, default=None,
                        help="Optional reference model.py used to detect chunk(k) divisibility constraints")
    parser.add_argument("--require-unaligned-ratio", type=float, default=0.5,
                        help="Minimum 512B unaligned ratio across non-empty non-scalar cases (default: 0.5)")
    parser.add_argument("--strict-ratio", action="store_true",
                        help="Exit with code 1 if final 512B unaligned ratio is below --require-unaligned-ratio")
    parser.add_argument("--print-loader", action="store_true",
                        help="Print `get_input_groups()` / `get_init_inputs()` snippet for `{output_dir}/model.py`")
    args = parser.parse_args()

    base_rows = [
        json.loads(line)
        for line in args.input_jsonl.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    expanded = expand_rows(
        base_rows,
        include_special_values=not args.no_special_values,
        include_medium_scale=not args.no_medium_scale,
        chunk_divisor=_chunk_divisor_from_model(args.model),
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in expanded),
        encoding="utf-8",
    )
    stats = suite_stats(expanded)
    bands = stats["scale_bands"]
    print(
        f"Expanded {len(base_rows)} base cases -> {stats['total_cases']} CANN Bench cases at {args.output}\n"
        f"  512B unaligned ratio: {stats['unaligned_512b']}/{stats['checked_non_empty']} "
        f"({stats['unaligned_ratio'] * 100:.1f}%, target >= {args.require_unaligned_ratio * 100:.0f}%)\n"
        f"  Scale bands (elements): small(<1e7)={bands['small']}, "
        f"medium(1e7..1e8)={bands['medium']}, large(>=1e8)={bands['large']}"
    )
    under_ratio = stats["checked_non_empty"] > 0 and stats["unaligned_ratio"] < args.require_unaligned_ratio
    if under_ratio:
        print(
            "WARNING: 512B unaligned ratio is below target! For coupled/multi-input operators "
            "(MatMul/Broadcast/Gather/etc.), add prime/unaligned shapes directly in base_cases.jsonl."
        )
    if bands["medium"] == 0 and bands["large"] == 0:
        print(
            "NOTE: No medium (>=10^7) or large (>=10^8) scale case present yet. Consider adding at least "
            "one medium/large case in base_cases.jsonl to stress multi-iteration UB loops and int64 offsets."
        )
    if args.print_loader:
        print(LOADER_SNIPPET)
    return 1 if (args.strict_ratio and under_ratio) else 0


if __name__ == "__main__":
    raise SystemExit(main())
