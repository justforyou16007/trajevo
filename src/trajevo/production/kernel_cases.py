"""Construct and persist an operator's hidden verification test suite at task-preparation time.

Following CANN Bench (arXiv:2607.20518 §2), the test suite for an operator is built once when the
problem is prepared (never regenerated on every verification run, and never fed back to an
assignment agent to edit the problem) and bound to the operator in `.trajevo/kernel_cases/` so
every subsequent run or re-import reuses the exact same suite.

How a suite is constructed from an operator's seed definition (`<id>_<Name>.json`):

1. **Base cases from the operator's seed rows**: preserve operator-specific preconditions (index
   bounds, grouping metadata, matching shapes across coupled inputs), tagged with `trajevo_range =
   "default"`.
2. **Unaligned / prime-sized shape expansion (CANN Bench §2)**: when an operator's tensor inputs
   share a single free shape (elementwise or scalar-parameterised operators) and fewer than 50% of
   its non-empty, non-scalar cases are unaligned to a 512-byte innermost row, prime-dimensioned
   cases (`1009`, `1021`, `1537`, `4097`, `1000003`) are synthesised across 1D–4D so at least half
   of the suite exercises unaligned tail tiles.
3. **Value-range expansion (CANN Bench Table 3)**: representative floating-point cases are
   duplicated across the paper's seven value distributions (`symmetric_small`, `symmetric_medium`,
   `symmetric_large`, `asymmetric`, `zero`, `type_boundary`, `special_values`), guaranteeing
   `symmetric_small`, `type_boundary`, and `special_values` are present.
4. **Deduplication**: `(total_elements, attributes_signature, value_range, dtypes_shapes)` tuples
   are deduplicated so redundant cases are not repeated.

 Also extracts two agent-safe views that leak zero test cases:
- `agent_reference_source(src)`: the PyTorch `Model` reference with all `.json` case-loading
  functions removed, so `environment/model.py` defines the operator and nothing else.
- `input_domain_summary(rows)`: only the dtypes and tensor ranks the operator must support, so the
  agent knows what types/ranks to implement and test on its own.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
from pathlib import Path

from filelock import FileLock

from trajevo.core.fsutil import read_json, write_json, write_text

SUITE_FORMAT = 6
KERNEL_CASES_DIR = Path(".trajevo/kernel_cases")
PUBLIC_CASE_LIMIT = 7
MAX_TOTAL_CASES = 30

# CANN Bench 2 (§2.3) seven purpose categories for case classification and balanced selection.
PURPOSE_CATEGORIES = (
    "hotspot",
    "shape",
    "tail",
    "dtype",
    "attribute",
    "boundary",
    "throughput",
)

# CANN Bench §2: 512-byte innermost alignment boundary and prime dimensions preferred for unaligned
# tail-tile stress testing.
ALIGNMENT_BYTES = 512
PRIME_DIMS = (1009, 1021, 1537, 4097, 1000003)
PRIME_SHAPES_BY_RANK: dict[int, tuple[list[int], ...]] = {
    1: ([1009], [4097], [1000003]),
    2: ([37, 1021], [67, 1537]),
    3: ([7, 19, 1009],),
    4: ([3, 5, 11, 1021],),
    5: ([2, 3, 5, 7, 1009],),
}

ELEMENT_BYTES: dict[str, int] = {
    "bool": 1, "int8": 1, "uint8": 1,
    "float16": 2, "fp16": 2, "bfloat16": 2, "bf16": 2, "int16": 2,
    "float32": 4, "fp32": 4, "int32": 4,
    "float64": 8, "fp64": 8, "int64": 8, "complex64": 8,
    "complex128": 16,
}
FLOAT_DTYPES = {"float16", "fp16", "bfloat16", "bf16", "float32", "fp32", "float64", "fp64"}

# CANN Bench Table 3 value distributions; symmetric_small, type_boundary, special_values are
# mandatory whenever the operator accepts unconstrained floating tensors.
VALUE_RANGES = (
    "symmetric_small",
    "symmetric_medium",
    "symmetric_large",
    "asymmetric",
    "zero",
    "type_boundary",
    "special_values",
)

CASE_LOADER_NAMES = frozenset({
    "get_input_groups",
    "get_inputs",
    "get_init_inputs",
    "get_init_inputs_per_case",
    "_load_cases",
    "_try_get_inputs",
})


def read_seed_rows(paths: list[Path]) -> list[dict]:
    """Read JSONL rows from the seed case file(s)."""
    rows: list[dict] = []
    for path in paths:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def seed_digest(reference: Path, case_files: list[Path], max_cases: int = MAX_TOTAL_CASES,
                private_ratio: float = 0.0) -> str:
    """Content digest of the operator's reference, seed case files, case budget and split ratio."""
    hasher = hashlib.sha256()
    hasher.update(f"format:{SUITE_FORMAT}\nmax_cases:{max_cases}\nprivate_ratio:{private_ratio:.6f}\n".encode())
    for item in [reference, *case_files]:
        hasher.update(item.name.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(item.read_bytes())
        hasher.update(b"\0")
    return hasher.hexdigest()[:16]


def _tensor_specs(row: dict) -> list[dict]:
    if isinstance(row.get("inputs"), list):
        return [inp for inp in row["inputs"]
                if isinstance(inp, dict) and inp.get("type") == "tensor" and isinstance(inp.get("shape"), list)]
    return []


def _attr_signature(row: dict) -> str:
    if isinstance(row.get("inputs"), list):
        attrs = [
            {k: v for k, v in inp.items() if k in ("name", "dtype", "value")}
            for inp in row["inputs"]
            if isinstance(inp, dict) and inp.get("type") != "tensor"
        ]
        return json.dumps(attrs, sort_keys=True, ensure_ascii=False)
    filtered = {k: v for k, v in row.items()
                if k != "case_id" and not str(k).startswith("trajevo_")}
    return json.dumps(filtered, sort_keys=True, ensure_ascii=False)


def _shapes_signature(row: dict) -> tuple[int, str]:
    specs = _tensor_specs(row)
    if specs:
        total = sum((math.prod(s["shape"]) if s["shape"] else 1) for s in specs)
        sig = json.dumps([(s.get("dtype"), s.get("shape")) for s in specs])
        return total, sig
    # CSV-style rows (`input_shape`, `x_shape`, `self_shape`, ...)
    shapes = {k: row[k] for k in sorted(row) if "shape" in k or k == "dtype"}
    return -1, json.dumps(shapes, sort_keys=True)


def _is_unaligned_512b(row: dict) -> bool | None:
    """True when at least one non-empty, non-scalar tensor has innermost row bytes not a multiple
    of 512B; False when all non-empty non-scalar tensors are 512B-aligned; None for empty/scalar."""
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
    """Whether tensor inputs across `rows` are unconstrained single-shape tensors (all tensors in
    each row share the exact same shape, no index `range` constraints, and no list/tuple shape
    attributes like LayerNorm's `normalized_shape`). Only then can we safely synthesise new prime
    shapes without violating cross-tensor dimension contracts."""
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
            else:
                if isinstance(inp.get("value"), (list, tuple, dict)):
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
    # CSV-style rows with a float `dtype`
    dtype = str(row.get("dtype", "")).strip().lower()
    return dtype in FLOAT_DTYPES


def _chunk_divisor_from_source(reference_source: str) -> int:
    """Detect fixed `chunk(k, ...)` divisors in `Model.forward` (e.g. SwiGLU's `chunk(2, dim=dim)`).
    When present, synthesised unaligned shapes keep the sliced axis divisible by `k` (e.g. `1022`
    for `k=2`, still non-512B-aligned) instead of injecting odd primes that break equal-chunk ops
    or pass accidentally via `3 -> (2, 1)` broadcasting."""
    if not reference_source:
        return 1
    try:
        tree = ast.parse(reference_source)
    except SyntaxError:
        return 1
    divisors: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
            if name == "chunk":
                # torch.chunk(x, chunks, ...) -> arg 1; x.chunk(chunks, ...) -> arg 0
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


def _row_dim_attr(row: dict) -> int | None:
    """Extract an integer `dim`/`axis` attribute value from a row if present."""
    for inp in row.get("inputs") or ():
        if isinstance(inp, dict) and inp.get("type") != "tensor":
            if str(inp.get("name", "")).lower() in ("dim", "axis"):
                val = inp.get("value")
                if isinstance(val, int) and not isinstance(val, bool):
                    return val
    return None


def _even_axes_from_seeds(rows: list[dict]) -> tuple[bool, bool]:
    """Check whether all non-empty seed shapes have even size on their target `dim` (or last dim)
    and/or on all axes, so synthesised shapes preserve parity constraints."""
    dim_sizes: list[int] = []
    all_sizes: list[int] = []
    for row in rows:
        dim = _row_dim_attr(row)
        for spec in _tensor_specs(row):
            sh = spec["shape"]
            if not sh or any(d <= 0 for d in sh):
                continue
            all_sizes.extend(sh)
            if dim is not None and -len(sh) <= dim < len(sh):
                dim_sizes.append(sh[dim])
            else:
                dim_sizes.append(sh[-1])
    even_dim = bool(dim_sizes) and all(d % 2 == 0 for d in dim_sizes)
    even_all = bool(all_sizes) and all(d % 2 == 0 for d in all_sizes)
    return even_dim, even_all


def _make_divisible_unaligned(dim_val: int, divisor: int, elem_bytes: int) -> int:
    """Round `dim_val` up to the nearest multiple of `divisor` whose row byte length is NOT a
    multiple of 512 bytes (so tail-tile coverage is preserved without violating divisibility)."""
    if divisor <= 1:
        return dim_val
    rem = dim_val % divisor
    candidate = dim_val if rem == 0 else dim_val + (divisor - rem)
    while (candidate * elem_bytes) % ALIGNMENT_BYTES == 0:
        candidate += divisor
    return candidate


def _adjust_shape_for_constraints(
    shape: list[int], row: dict, *, chunk_divisor: int, even_dim: bool
) -> list[int]:
    """Adjust a synthesised prime shape to honour `chunk(k)` / even-axis constraints while staying
    non-512B-aligned."""
    divisor = math.lcm(chunk_divisor, 2 if even_dim else 1)
    if divisor <= 1 or not shape:
        return list(shape)
    specs = _tensor_specs(row)
    eb = ELEMENT_BYTES.get(str(specs[0].get("dtype", "float32")), 4) if specs else 4
    out = list(shape)
    dim = _row_dim_attr(row)
    if dim is not None and -len(out) <= dim < len(out):
        axis = dim if dim >= 0 else len(out) + dim
        out[axis] = _make_divisible_unaligned(out[axis], divisor, eb)
    elif chunk_divisor > 1:
        # Without an explicit dim attribute, `chunk` commonly slices the last axis.
        out[-1] = _make_divisible_unaligned(out[-1], divisor, eb)
    return out


def _synthesise_unaligned_prime_rows(rows: list[dict], reference_source: str = "") -> list[dict]:
    """Add prime-dimensioned unaligned cases until >= 50% of non-empty non-scalar cases are
    unaligned to 512 bytes, when the operator's shape contract allows free resizing."""
    if not _has_free_single_shape(rows):
        return []
    flags = [flag for flag in (_is_unaligned_512b(r) for r in rows) if flag is not None]
    unaligned = sum(1 for flag in flags if flag)
    total = len(flags)
    # Even if already >= 50%, ensure at least 2 prime-sized cases exist when shapes are free.
    needed = max(2, math.ceil((total - 2 * unaligned) + 1) if total and unaligned * 2 < total else 2)

    templates = [r for r in rows if _tensor_specs(r) and all(
        all(d > 0 for d in s["shape"]) for s in _tensor_specs(r)
    )] or rows[:1]
    if not templates:
        return []

    chunk_divisor = _chunk_divisor_from_source(reference_source)
    even_dim, _ = _even_axes_from_seeds(rows)
    # Only enforce even_dim when `chunk` is detected OR when every seed has an explicit `dim`/`axis`
    # attribute whose size is even across multiple seeds (avoid restricting plain ReLU on [256]).
    has_dim_attr = any(_row_dim_attr(r) is not None for r in rows)
    enforce_even_dim = (chunk_divisor > 1) or (has_dim_attr and even_dim and len(rows) >= 2)

    observed_ranks = sorted({len(s["shape"]) for r in rows for s in _tensor_specs(r) if len(s["shape"]) >= 1})
    ranks = [rk for rk in observed_ranks if rk in PRIME_SHAPES_BY_RANK] or [1, 2]

    candidates: list[list[int]] = []
    max_per_rank = max(len(PRIME_SHAPES_BY_RANK[rk]) for rk in ranks)
    for slot in range(max_per_rank):
        for rk in ranks:
            if slot < len(PRIME_SHAPES_BY_RANK[rk]):
                candidates.append(PRIME_SHAPES_BY_RANK[rk][slot])
    needed = max(needed, len(ranks))

    added: list[dict] = []
    for idx in range(needed):
        template = copy.deepcopy(templates[idx % len(templates)])
        # Pick a candidate rank compatible with the template's `dim` attribute (if any).
        dim = _row_dim_attr(template)
        pool = [c for c in candidates if dim is None or -len(c) <= dim < len(c)] or candidates
        raw_shape = list(pool[idx % len(pool)])
        shape = _adjust_shape_for_constraints(
            raw_shape, template, chunk_divisor=chunk_divisor, even_dim=enforce_even_dim
        )
        for inp in template["inputs"]:
            if isinstance(inp, dict) and inp.get("type") == "tensor" and isinstance(inp.get("shape"), list):
                inp["shape"] = list(shape)
        template["trajevo_range"] = "default"
        template["trajevo_note"] = f"prime unaligned shape {shape}"
        added.append(template)
    return added


def _pick_float_representatives(rows: list[dict]) -> list[tuple[int, dict]]:
    """Pick representative non-empty float rows across distinct dtypes (and non-trivial size) so
    CANN Bench's value-range table is applied without multiplying the whole file 8x."""
    chosen: list[tuple[int, dict]] = []
    seen_dtypes: set[str] = set()
    # Prefer unaligned rows with >= 8 elements so value-range expansion exercises tail tiles
    # (e.g. ±Inf/NaN at the flattened tail) and keeps the suite's >= 50% 512B unaligned ratio.
    ordered = sorted(
        enumerate(rows),
        key=lambda pair: (
            0 if _is_unaligned_512b(pair[1]) else 1,
            0 if any(math.prod(s["shape"]) >= 8 for s in _tensor_specs(pair[1]) if s["shape"]) else 1,
            pair[0],
        ),
    )
    for idx, row in ordered:
        if not _has_movable_float(row):
            continue
        specs = _tensor_specs(row)
        dtype = str(specs[0].get("dtype")) if specs else str(row.get("dtype", "float"))
        if dtype not in seen_dtypes:
            seen_dtypes.add(dtype)
            chosen.append((idx, row))
    return chosen


def _primary_numel(row: dict) -> int:
    specs = _tensor_specs(row)
    if not specs:
        return 0
    return max((math.prod(s["shape"]) if s["shape"] else 1) for s in specs)


def _is_non_empty_row(row: dict) -> bool:
    specs = _tensor_specs(row)
    return not specs or all(all(d > 0 for d in s["shape"]) for s in specs)


def _classify_row_purposes(
    rows: list[dict],
    median_numel: float,
    max_numel: int,
) -> list[str]:
    """Assign each row a primary CANN Bench 2 (§2.3) purpose tag:
    `hotspot`, `shape`, `tail`, `dtype`, `attribute`, `boundary`, `throughput`.
    """
    seen_dtypes: set[str] = set()
    seen_attrs: set[str] = set()
    seen_ranks: set[int] = set()
    purposes: list[str] = []

    throughput_cutoff = max(int(max_numel * 0.5), 65_536) if max_numel > 0 else 65_536

    for row in rows:
        vr = row.get("trajevo_range", "default")
        note = str(row.get("trajevo_note", ""))
        specs = _tensor_specs(row)
        numel = _primary_numel(row)
        dtype = str(specs[0].get("dtype", "any")) if specs else "any"
        rank = len(specs[0]["shape"]) if specs else -1
        attr = _attr_signature(row)

        if vr in ("type_boundary", "special_values", "zero") or not _is_non_empty_row(row) or (0 < numel <= 16):
            tag = "boundary"
        elif note.startswith("prime unaligned") or _is_unaligned_512b(row):
            tag = "tail"
        elif numel >= throughput_cutoff and max_numel >= 4096:
            tag = "throughput"
        elif dtype not in seen_dtypes and len(seen_dtypes) >= 1:
            tag = "dtype"
        elif attr not in seen_attrs and len(seen_attrs) >= 1:
            tag = "attribute"
        elif rank not in seen_ranks and len(seen_ranks) >= 1:
            tag = "shape"
        else:
            tag = "hotspot"

        seen_dtypes.add(dtype)
        seen_attrs.add(attr)
        seen_ranks.add(rank)
        purposes.append(tag)
    return purposes


def _row_purpose_tags(row: dict, all_rows: list[dict]) -> set[str]:
    """All CANN Bench 2 purpose categories that `row` can legitimately satisfy."""
    tags: set[str] = set()
    vr = row.get("trajevo_range", "default")
    note = str(row.get("trajevo_note", ""))
    numel = _primary_numel(row)
    non_empty = _is_non_empty_row(row)

    all_numels = sorted(_primary_numel(r) for r in all_rows if _is_non_empty_row(r) and _primary_numel(r) > 0)
    max_numel = all_numels[-1] if all_numels else 0
    min_numel = all_numels[0] if all_numels else 0

    if vr in ("type_boundary", "special_values", "zero") or not non_empty or (0 < numel <= max(min_numel, 16)):
        tags.add("boundary")
    if note.startswith("prime unaligned") or _is_unaligned_512b(row):
        tags.add("tail")
    if non_empty and max_numel > 0 and numel >= max(int(max_numel * 0.5), min(max_numel, 1)):
        tags.add("throughput")
    if non_empty:
        tags.add("hotspot")
        tags.add("shape")
        tags.add("dtype")
        tags.add("attribute")
    return tags


def select_public_rows(seed_rows: list[dict], limit: int = PUBLIC_CASE_LIMIT) -> list[dict]:
    """Select a lightweight, purpose-balanced representative public subset from `seed_rows` for
    the solver workspace (`public_cases.json`), following CANN Bench 2 §2.3 (C1 + C2):

    - Ensures every applicable CANN Bench 2 purpose category (`hotspot`, `shape`, `tail`, `dtype`,
      `attribute`, `boundary`, `throughput`) gets at least one representative whenever the seed
      set contains a candidate for it (up to `limit`, default 7).
    - Keeps public cases lightweight for fast local solver iteration: within each category or
      `(dtype, rank)` bucket, prefers smaller/medium non-empty shapes (except for `throughput`,
      which picks a moderately large representative rather than the absolute heaviest stress case
      when multiple large options exist).
    Never mutates seed schemas or adds `trajevo_range` fields.
    """
    if not seed_rows:
        return []
    cap = max(1, min(limit, len(seed_rows)))
    selected: list[dict] = []
    chosen_indices: set[int] = set()

    def _pair(row: dict) -> tuple[str, int]:
        specs = _tensor_specs(row)
        if specs:
            return str(specs[0].get("dtype", "any")), len(specs[0]["shape"])
        return str(row.get("dtype", "any")), -1

    def _numel(idx: int) -> int:
        return _primary_numel(seed_rows[idx])

    def _take(idx: int) -> bool:
        if idx in chosen_indices or len(selected) >= cap:
            return False
        chosen_indices.add(idx)
        selected.append(copy.deepcopy(seed_rows[idx]))
        return True

    # Sort non-empty indices by ascending element count so lightweight cases are preferred first (C2).
    non_empty_indices = sorted(
        (i for i, r in enumerate(seed_rows) if _is_non_empty_row(r)),
        key=lambda i: (_numel(i), i),
    )
    all_indices = list(range(len(seed_rows)))

    # 1. `hotspot`: clean, typical small-to-medium non-empty seed (median-ish or smallest >= 64 elems).
    hotspot_pool = [i for i in non_empty_indices if _numel(i) >= 64] or non_empty_indices
    if hotspot_pool:
        _take(hotspot_pool[0])

    # 2. `tail`: lightest non-512B-aligned seed row (if any exists in seeds).
    tail_pool = [i for i in non_empty_indices if i not in chosen_indices and _is_unaligned_512b(seed_rows[i])]
    if tail_pool:
        _take(tail_pool[0])

    # 3. `dtype`: lightest seed introducing a dtype not yet covered.
    covered_dtypes = {_pair(seed_rows[i])[0] for i in chosen_indices}
    dtype_pool = [i for i in non_empty_indices if i not in chosen_indices and _pair(seed_rows[i])[0] not in covered_dtypes]
    if dtype_pool:
        _take(dtype_pool[0])

    # 4. `shape`: lightest seed introducing a rank not yet covered (or distinct shape).
    covered_ranks = {_pair(seed_rows[i])[1] for i in chosen_indices}
    shape_pool = [i for i in non_empty_indices if i not in chosen_indices and _pair(seed_rows[i])[1] not in covered_ranks]
    if not shape_pool:
        covered_shapes = {_shapes_signature(seed_rows[i]) for i in chosen_indices}
        shape_pool = [i for i in non_empty_indices if i not in chosen_indices and _shapes_signature(seed_rows[i]) not in covered_shapes]
    if shape_pool:
        _take(shape_pool[0])

    # 5. `attribute`: lightest seed introducing an attribute signature not yet covered.
    covered_attrs = {_attr_signature(seed_rows[i]) for i in chosen_indices}
    attr_pool = [i for i in non_empty_indices if i not in chosen_indices and _attr_signature(seed_rows[i]) not in covered_attrs]
    if attr_pool:
        _take(attr_pool[0])

    # 6. `boundary`: smallest/edge seed (empty or smallest numel).
    boundary_pool = [i for i in all_indices if i not in chosen_indices and not _is_non_empty_row(seed_rows[i])]
    if not boundary_pool:
        boundary_pool = [i for i in non_empty_indices if i not in chosen_indices]
    if boundary_pool:
        _take(boundary_pool[0])

    # 7. `throughput`: a larger representative (75th-percentile when multiple remain so local iteration
    #    stays fast while still exercising multi-core throughput, reserving the heaviest stress shapes
    #    for the hidden private split).
    rem_non_empty = [i for i in non_empty_indices if i not in chosen_indices]
    if rem_non_empty:
        pick_pos = min(len(rem_non_empty) - 1, max(0, int(len(rem_non_empty) * 0.75)))
        _take(rem_non_empty[pick_pos])

    # Fill any remaining slots up to `cap`: prefer distinct (dtype, rank) pairs (lightest first),
    # then remaining lightweight non-empty seeds, then any remaining seeds.
    seen_pairs = {_pair(seed_rows[i]) for i in chosen_indices}
    for idx in non_empty_indices:
        if len(selected) >= cap:
            break
        pair = _pair(seed_rows[idx])
        if idx not in chosen_indices and pair not in seen_pairs:
            seen_pairs.add(pair)
            _take(idx)
    for idx in (*non_empty_indices, *all_indices):
        if len(selected) >= cap:
            break
        _take(idx)

    return selected


def _dedup_key(row: dict, value_range: str) -> tuple[int, str, str, str]:
    total_elems, shapes_sig = _shapes_signature(row)
    return (total_elems, _attr_signature(row), value_range, shapes_sig)


def _cap_suite_rows(
    prepared: list[dict],
    public_rows: list[dict],
    max_cases: int,
) -> list[dict]:
    """Bound the combined public + private suite to at most `max_cases` entries while preserving:
    1. Every selected public case (so the verifier always checks everything the solver saw);
    2. Mandatory CANN Bench value-range coverage (`symmetric_small`, `type_boundary`,
       `special_values`, plus the remaining 4 value ranges when budget permits);
    3. Throughput stress guarantee: at least the largest non-empty `default` cases (CANN Bench 2 C1)
       so performance benchmarking always includes large-shape throughput cases;
    4. Synthesised 512B-unaligned prime-shape cases across ranks (`tail`);
    5. Distinct `dtype`, `shape` (rank), and `attribute` coverage;
    6. Remaining seed cases (512B-unaligned first, then evenly spaced) up to `max_cases`."""
    if max_cases <= 0 or len(prepared) <= max_cases:
        return prepared

    public_keys = {_dedup_key(r, "default") for r in public_rows}
    chosen_indices: list[int] = []
    chosen_set: set[int] = set()

    def take(idx: int) -> bool:
        if idx in chosen_set or len(chosen_indices) >= max_cases:
            return False
        chosen_set.add(idx)
        chosen_indices.append(idx)
        return True

    # Priority 1: all public cases (kept first so public subset is always contained in prepared).
    for idx, row in enumerate(prepared):
        if row.get("trajevo_range") == "default" and _dedup_key(row, "default") in public_keys:
            take(idx)

    # Priority 2: throughput stress guarantee (top 2 largest normal default cases so speedup
    # benchmarking always tests real high-throughput shapes, not just small seeds).
    normal_default_by_size = sorted(
        (
            idx for idx, row in enumerate(prepared)
            if row.get("trajevo_range") == "default" and _is_non_empty_row(row) and _primary_numel(row) > 0
        ),
        key=lambda idx: (_primary_numel(prepared[idx]), idx),
        reverse=True,
    )
    for idx in normal_default_by_size[:2]:
        take(idx)

    # Priority 3: value-range cases — first guarantee mandatory CANN Bench ranges
    # (`symmetric_small`, `type_boundary`, `special_values`) for at least one representative,
    # then cover the remaining 4 ranges (`symmetric_medium`, `symmetric_large`, `asymmetric`, `zero`).
    mandatory_ranges = ("symmetric_small", "type_boundary", "special_values")
    secondary_ranges = ("symmetric_medium", "symmetric_large", "asymmetric", "zero")
    for bucket in (mandatory_ranges, secondary_ranges):
        for vr in bucket:
            for idx, row in enumerate(prepared):
                if row.get("trajevo_range") == vr:
                    if take(idx):
                        break

    # Priority 4: prime unaligned shape cases (exercises non-512B tail tiles across ranks).
    prime_indices = [
        idx for idx, row in enumerate(prepared)
        if str(row.get("trajevo_note", "")).startswith("prime unaligned")
    ]
    for idx in prime_indices:
        take(idx)

    # Priority 5: guarantee every distinct dtype, rank, and attribute signature is represented.
    covered_dtypes = {
        str(_tensor_specs(prepared[i])[0].get("dtype", "any"))
        for i in chosen_indices if _tensor_specs(prepared[i])
    }
    covered_ranks = {
        len(_tensor_specs(prepared[i])[0]["shape"])
        for i in chosen_indices if _tensor_specs(prepared[i])
    }
    covered_attrs = {_attr_signature(prepared[i]) for i in chosen_indices}
    for idx, row in enumerate(prepared):
        if idx in chosen_set:
            continue
        specs = _tensor_specs(row)
        dt = str(specs[0].get("dtype", "any")) if specs else "any"
        rk = len(specs[0]["shape"]) if specs else -1
        attr = _attr_signature(row)
        if dt not in covered_dtypes or rk not in covered_ranks or attr not in covered_attrs:
            if take(idx):
                covered_dtypes.add(dt)
                covered_ranks.add(rk)
                covered_attrs.add(attr)

    # Priority 6: additional per-dtype value-range rows (e.g. second dtype's mandatory ranges).
    for vr in (*mandatory_ranges, *secondary_ranges):
        for idx, row in enumerate(prepared):
            if row.get("trajevo_range") == vr:
                take(idx)

    # Priority 7: remaining seed cases, preferring 512B-unaligned rows first, then evenly spaced.
    remaining = [idx for idx in range(len(prepared)) if idx not in chosen_set]
    unaligned_rem = [idx for idx in remaining if _is_unaligned_512b(prepared[idx])]
    aligned_rem = [idx for idx in remaining if idx not in set(unaligned_rem)]
    for pool in (unaligned_rem, aligned_rem):
        slots = max_cases - len(chosen_indices)
        if slots <= 0:
            break
        if len(pool) <= slots:
            for idx in pool:
                take(idx)
        else:
            step = len(pool) / slots
            for k in range(slots):
                take(pool[int(k * step)])

    chosen_indices.sort()
    return [prepared[idx] for idx in chosen_indices]


def _annotate_purposes(rows: list[dict]) -> list[dict]:
    """Attach a `trajevo_purpose` tag (one of CANN Bench 2's 7 purpose categories) to each row."""
    non_empty_numels = sorted(_primary_numel(r) for r in rows if _is_non_empty_row(r) and _primary_numel(r) > 0)
    median_numel = float(non_empty_numels[len(non_empty_numels) // 2]) if non_empty_numels else 0.0
    max_numel = non_empty_numels[-1] if non_empty_numels else 0
    purposes = _classify_row_purposes(rows, median_numel=median_numel, max_numel=max_numel)
    for row, tag in zip(rows, purposes):
        row["trajevo_purpose"] = tag
    return rows


def split_suite_rows(
    suite_rows: list[dict],
    seed_public_rows: list[dict],
    private_ratio: float = 0.0,
) -> tuple[list[dict], list[dict]]:
    """Split a prepared suite into the public case file and hidden private remainder.

    `private_ratio` is the fraction of the prepared suite held back from the solver environment.
    Default `0.0` keeps the split machinery intact while placing every verification case in the
    public set. Seed-representative rows selected by `select_public_rows` always remain public.
    """
    ratio = max(0.0, min(1.0, float(private_ratio)))
    if ratio <= 0.0 or not suite_rows:
        return list(suite_rows), []
    private_target = min(len(suite_rows) - 1, max(1, int(round(len(suite_rows) * ratio))))
    public_target = max(1, len(suite_rows) - private_target)
    seed_keys = {_dedup_key(r, "default") for r in seed_public_rows}
    public_indices: list[int] = []
    public_set: set[int] = set()
    for idx, row in enumerate(suite_rows):
        if row.get("trajevo_range") == "default" and _dedup_key(row, "default") in seed_keys:
            public_indices.append(idx)
            public_set.add(idx)
    for idx in range(len(suite_rows)):
        if len(public_indices) >= public_target:
            break
        if idx not in public_set:
            public_indices.append(idx)
            public_set.add(idx)
    public_indices.sort()
    public_rows = [suite_rows[idx] for idx in public_indices]
    private_rows = [row for idx, row in enumerate(suite_rows) if idx not in public_set]
    return public_rows, private_rows


def construct_suite_rows(
    seed_rows: list[dict],
    reference_source: str = "",
    public_rows: list[dict] | None = None,
    max_cases: int = MAX_TOTAL_CASES,
) -> list[dict]:
    """Construct the operator's full verification case list (public + private) following CANN Bench
    v2 §2.3, capped to at most `max_cases` total entries and tagged with `trajevo_purpose`."""
    prepared: list[dict] = []
    seen: set[tuple[int, str, str, str]] = set()

    def add(row: dict, value_range: str, note: str) -> None:
        entry = copy.deepcopy(row)
        entry["trajevo_range"] = value_range
        entry["trajevo_note"] = note
        key = _dedup_key(entry, value_range)
        if key in seen:
            return
        seen.add(key)
        prepared.append(entry)

    # 1. Seed cases (default distribution, preserving all operator preconditions).
    for idx, row in enumerate(seed_rows):
        add(row, "default", f"seed case {idx}")

    # 2. Prime-sized unaligned shape cases (CANN Bench §2 >= 50% unaligned rule), honouring
    #    `chunk(k)` / even-axis parity constraints detected from the reference model and seeds.
    for extra in _synthesise_unaligned_prime_rows(seed_rows, reference_source=reference_source):
        add(extra, extra["trajevo_range"], extra["trajevo_note"])

    # 3. Value-range expansion across CANN Bench Table 3 (guaranteed symmetric_small,
    #    type_boundary, special_values + symmetric_medium/large, asymmetric, zero).
    #    Pick representatives from `prepared` (after prime expansion) so unaligned rows are chosen
    #    first and the suite maintains >= 50% 512B unaligned coverage.
    for base_idx, rep in _pick_float_representatives(prepared):
        for value_range in VALUE_RANGES:
            add(rep, value_range, f"case {base_idx} in {value_range}")

    effective_public = select_public_rows(seed_rows) if public_rows is None else public_rows
    capped = _cap_suite_rows(prepared, effective_public, max_cases)
    return _annotate_purposes(capped)


def prepare_operator_cases(project_root: Path, operator_name: str, reference: Path,
                           primary_cases: Path, extra_cases: tuple[Path, ...] = (),
                           max_cases: int = MAX_TOTAL_CASES,
                           private_ratio: float = 0.0) -> tuple[Path, dict]:
    """Ensure the prepared public + private test suite for `operator_name` exists in
    `<project>/.trajevo/kernel_cases/` and return `(suite_dir, manifest)`.

    - `public_cases.json`: cases exposed in `environment/`. `private_ratio=0.0` (default) keeps
      every prepared verification case public; a positive ratio holds back that fraction as the
      hidden private set while preserving the split machinery.
    - `prepared_cases.json` (plus `<op>.json` / `model.json`): full public + private suite
      (capped to at most `max_cases`, default 30: public seeds + prime/unaligned tail-tile cases +
      CANN Bench value distributions) kept strictly inside `tests/task/` for independent
      verification.
    """
    ratio = max(0.0, min(1.0, float(private_ratio)))
    store_dir = project_root.resolve() / KERNEL_CASES_DIR / operator_name
    manifest_path = store_dir / "manifest.json"
    all_case_files = [primary_cases, *extra_cases]
    digest = seed_digest(reference, all_case_files, max_cases=max_cases, private_ratio=ratio)

    def _cached_manifest() -> dict | None:
        if not manifest_path.is_file():
            return None
        try:
            existing = read_json(manifest_path)
        except (OSError, ValueError):
            return None
        try:
            cached_ratio = float(existing.get("private_case_ratio", 0.0))
        except (TypeError, ValueError):
            cached_ratio = -1.0
        if (existing.get("format") == SUITE_FORMAT
                and existing.get("seed_digest") == digest
                and cached_ratio == ratio
                and (store_dir / "prepared_cases.json").is_file()
                and (store_dir / "public_cases.json").is_file()):
            return existing
        return None

    if cached := _cached_manifest():
        return store_dir, cached

    store_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = store_dir.parent / f".{operator_name}.lock"
    with FileLock(str(lock_path), timeout=120):
        if cached := _cached_manifest():
            return store_dir, cached

        store_dir.mkdir(parents=True, exist_ok=True)
        # Build prepared suite from the file the reference actually reads: if `extra_cases` holds a
        # single differently-named file (like `AngleV2.json` for `6_AngleV2.py`), expand that file too.
        target_source = extra_cases[0] if len(extra_cases) == 1 else primary_cases
        seed_rows = read_seed_rows([target_source])
        reference_source = reference.read_text(encoding="utf-8", errors="replace")
        seed_public_rows = select_public_rows(seed_rows, limit=min(PUBLIC_CASE_LIMIT, max_cases))
        suite_rows = construct_suite_rows(
            seed_rows, reference_source=reference_source, public_rows=seed_public_rows, max_cases=max_cases
        )
        public_rows, private_rows = split_suite_rows(suite_rows, seed_public_rows, ratio)

        public_text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in public_rows)
        write_text(store_dir / "public_cases.json", public_text)

        jsonl_text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in suite_rows)
        write_text(store_dir / "prepared_cases.json", jsonl_text)
        # Write under the filenames the unmodified reference `get_input_groups()` opens so every
        # prepared row is materialised natively by the reference's own input builder.
        write_text(store_dir / primary_cases.name, jsonl_text)
        write_text(store_dir / "model.json", jsonl_text)
        for extra in extra_cases:
            if extra == target_source:
                write_text(store_dir / extra.name, jsonl_text)
            else:
                write_text(store_dir / extra.name, extra.read_text(encoding="utf-8", errors="replace"))

        purpose_counts: dict[str, int] = {}
        for r in suite_rows:
            tag = str(r.get("trajevo_purpose", "hotspot"))
            purpose_counts[tag] = purpose_counts.get(tag, 0) + 1
        public_purposes = _classify_row_purposes(
            public_rows,
            median_numel=0.0,
            max_numel=max((_primary_numel(r) for r in public_rows if _is_non_empty_row(r)), default=0),
        )
        summary = input_domain_summary(seed_rows)
        manifest = {
            "format": SUITE_FORMAT,
            "operator": operator_name,
            "seed_digest": digest,
            "seed_cases": len(seed_rows),
            "public_cases": len(public_rows),
            "prepared_cases": len(suite_rows),
            "private_cases": len(private_rows),
            "private_case_ratio": ratio,
            "target_source": target_source.name,
            "ranges": sorted({r.get("trajevo_range", "default") for r in suite_rows}),
            "purposes": purpose_counts,
            "public_purposes": sorted(set(public_purposes)),
            "domain": summary,
        }
        write_json(manifest_path, manifest)
        return store_dir, manifest


def agent_reference_source(source: str) -> str:
    """Strip test-case loading functions (`get_input_groups`, `get_inputs`, `_load_cases`, JSON
    readers) from the benchmark's `.py` file while keeping `Model` and every helper or constant
    `Model` transitively references.

    Across all 1,012 operators in the benchmark, `Model` has zero dependencies on those functions,
    so the stripped `model.py` is a clean, self-contained PyTorch specification that leaks no
    test cases or `.json` filenames.
    """
    tree = ast.parse(source)
    defs: dict[str, ast.AST] = {}
    case_loaders: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs[node.name] = node
            segment = ast.get_source_segment(source, node) or ""
            if node.name in CASE_LOADER_NAMES or ".json" in segment or "_load_cases" in segment:
                case_loaders.add(node.name)

    # Protect anything `Model` transitively uses, just in case a custom benchmark file shares a helper.
    needed: set[str] = set()
    queue = ["Model"]
    while queue:
        current = queue.pop()
        if current in needed or current not in defs:
            continue
        needed.add(current)
        for sub in ast.walk(defs[current]):
            if isinstance(sub, ast.Name) and sub.id in defs and sub.id not in needed:
                queue.append(sub.id)
    removable = case_loaders - needed

    lines = source.splitlines(keepends=True)
    drop_line_indices: set[int] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in removable:
            start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
            end = node.end_lineno or node.lineno
            drop_line_indices.update(range(start, end))

    kept = [line for idx, line in enumerate(lines) if idx not in drop_line_indices]
    rendered = "".join(kept).rstrip() + "\n"
    # Sanity-check that the stripped file still parses cleanly.
    ast.parse(rendered)
    return rendered


def input_domain_summary(seed_rows: list[dict]) -> list[str]:
    """Summarise only the dtypes and tensor ranks the operator supports, without revealing any
    concrete shapes, attribute values, or test cases."""
    if not seed_rows:
        return []
    first = seed_rows[0]
    if isinstance(first.get("inputs"), list):
        positions: dict[int, dict] = {}
        for row in seed_rows:
            for idx, inp in enumerate(row.get("inputs") or []):
                if not isinstance(inp, dict):
                    continue
                slot = positions.setdefault(idx, {
                    "name": inp.get("name", f"arg_{idx}"),
                    "kind": inp.get("type", "tensor"),
                    "dtypes": set(),
                    "ranks": set(),
                })
                if inp.get("dtype"):
                    slot["dtypes"].add(str(inp["dtype"]))
                if isinstance(inp.get("shape"), list):
                    slot["ranks"].add(len(inp["shape"]))
        out = []
        for idx in sorted(positions):
            slot = positions[idx]
            dtypes = ", ".join(sorted(slot["dtypes"])) or "any"
            if slot["kind"] == "tensor" and slot["ranks"]:
                ranks = ", ".join(f"{r}D" for r in sorted(slot["ranks"]))
                out.append(f"`{slot['name']}` (tensor): dtypes [{dtypes}], ranks [{ranks}]")
            else:
                out.append(f"`{slot['name']}` ({slot['kind']}): types [{dtypes}]")
        return out

    dtypes = sorted({str(row["dtype"]) for row in seed_rows if row.get("dtype")})
    if dtypes:
        return [f"Supported tensor dtypes: [{', '.join(dtypes)}]"]
    return []
