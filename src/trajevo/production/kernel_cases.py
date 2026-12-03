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

from trajevo.core.fsutil import read_json, write_json, write_text

SUITE_FORMAT = 1
KERNEL_CASES_DIR = Path(".trajevo/kernel_cases")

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


def seed_digest(reference: Path, case_files: list[Path]) -> str:
    """Content digest of the operator's reference and seed case files."""
    hasher = hashlib.sha256()
    hasher.update(f"format:{SUITE_FORMAT}\n".encode())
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
                if k not in ("case_id", "trajevo_range", "trajevo_note")}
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


def _synthesise_unaligned_prime_rows(rows: list[dict]) -> list[dict]:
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
        shape = list(candidates[idx % len(candidates)])
        template = copy.deepcopy(templates[idx % len(templates)])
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


def construct_suite_rows(seed_rows: list[dict]) -> list[dict]:
    """Construct the operator's full verification case list following CANN Bench §2."""
    prepared: list[dict] = []
    seen: set[tuple[int, str, str, str]] = set()

    def add(row: dict, value_range: str, note: str) -> None:
        entry = copy.deepcopy(row)
        entry["trajevo_range"] = value_range
        entry["trajevo_note"] = note
        total_elems, shapes_sig = _shapes_signature(entry)
        key = (total_elems, _attr_signature(entry), value_range, shapes_sig)
        if key in seen:
            return
        seen.add(key)
        prepared.append(entry)

    # 1. Seed cases (default distribution, preserving all operator preconditions).
    for idx, row in enumerate(seed_rows):
        add(row, "default", f"seed case {idx}")

    # 2. Prime-sized unaligned shape cases (CANN Bench §2 >= 50% unaligned rule).
    for extra in _synthesise_unaligned_prime_rows(seed_rows):
        add(extra, extra["trajevo_range"], extra["trajevo_note"])

    # 3. Value-range expansion across CANN Bench Table 3 (guaranteed symmetric_small,
    #    type_boundary, special_values + symmetric_medium/large, asymmetric, zero).
    for base_idx, rep in _pick_float_representatives(seed_rows):
        for value_range in VALUE_RANGES:
            add(rep, value_range, f"seed case {base_idx} in {value_range}")

    return prepared


def prepare_operator_cases(project_root: Path, operator_name: str, reference: Path,
                           primary_cases: Path, extra_cases: tuple[Path, ...] = ()) -> tuple[Path, dict]:
    """Ensure the prepared test suite for `operator_name` exists in `<project>/.trajevo/kernel_cases/`
    and return `(suite_dir, manifest)`.

    If an up-to-date suite matching the operator's seed files already exists on disk, it is reused
    directly without regenerating.
    """
    store_dir = project_root.resolve() / KERNEL_CASES_DIR / operator_name
    manifest_path = store_dir / "manifest.json"
    all_case_files = [primary_cases, *extra_cases]
    digest = seed_digest(reference, all_case_files)

    if manifest_path.is_file():
        try:
            existing = read_json(manifest_path)
        except (OSError, ValueError):
            existing = {}
        if (existing.get("format") == SUITE_FORMAT
                and existing.get("seed_digest") == digest
                and (store_dir / "prepared_cases.json").is_file()):
            return store_dir, existing

    store_dir.mkdir(parents=True, exist_ok=True)
    # Build prepared suite from the file the reference actually reads: if `extra_cases` holds a
    # single differently-named file (like `AngleV2.json` for `6_AngleV2.py`), expand that file too.
    target_source = extra_cases[0] if len(extra_cases) == 1 else primary_cases
    seed_rows = read_seed_rows([target_source])
    suite_rows = construct_suite_rows(seed_rows)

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

    summary = input_domain_summary(seed_rows)
    manifest = {
        "format": SUITE_FORMAT,
        "operator": operator_name,
        "seed_digest": digest,
        "seed_cases": len(seed_rows),
        "prepared_cases": len(suite_rows),
        "ranges": sorted({r.get("trajevo_range", "default") for r in suite_rows}),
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
