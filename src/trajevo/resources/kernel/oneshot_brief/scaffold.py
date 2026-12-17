#!/usr/bin/env python3
"""Deterministic scaffolding generator for the AscendC operator bundle.

Vendored verbatim from the distillation pilot (`scaffold.py`) so the `ops.h` / `register.cpp`
pair a P1-cb2fix brief describes is the pair that gets built. Its own signature derivation —
annotated module-level op function first, `Model.forward` names second — is the one the pilot
graded against; TrajEvo's `kernel_skeleton` derives a different (more literal) one, and mixing
the two inside a single delivery does not link.

Why this exists
---------------
A candidate bundle is five files. Two of them are pure boilerplate that depends
only on the operator's *signature*, never on its implementation:

    kernel/ops.h        the C++ declaration of the entry point
    kernel/register.cpp the TORCH_LIBRARY schema string + impl binding

Measured over the 60-op bounded campaign (iter_bounded_60_1214), ops.h averaged
408 bytes with cv=0.36 and register.cpp 477 bytes with cv=0.29 across all 60
operators -- the variance is entirely the parameter list. Asking the model to
emit them every round buys nothing and costs two failure modes that actually
fired in that run:

  * `no template named 'GlobalTensor'` in cross_entropy_loss -- a hand-written
    kernel file drifted out of sync with the rest of the bundle
  * several ops where the schema string in register.cpp did not match the
    op_host call signature (`Expected 3 arguments but found 4` at load time)

So: derive the signature from the bench spec (the ground truth), emit the two
boilerplate files deterministically, and let the model write only the three
files that require judgement (op_kernel, op_host, model_new_ascendc.py).

This module never decides anything semantic. It parses and renders; if the
signature cannot be derived it says so and the caller falls back to asking the
model, so behaviour on an unparseable op is unchanged.

Usage
-----
    python scaffold.py --op 139_RmsNorm              # print to stdout
    python scaffold.py --op 139_RmsNorm --out DIR    # write ops.h/register.cpp
    python scaffold.py --op rms_norm --check         # diff against existing files
"""
from __future__ import annotations

import argparse
import ast
import json
import pathlib
import re
from typing import Any, Dict, List, Optional, Tuple

BASE = pathlib.Path(__file__).resolve().parent

# dtype name in the bench json -> C++ type used in the torch schema
_DTYPE_TO_TENSOR = {
    "float32": "Tensor", "float": "Tensor", "fp32": "Tensor",
    "float16": "Tensor", "fp16": "Tensor", "half": "Tensor",
    "bfloat16": "Tensor", "bf16": "Tensor",
    "int8": "Tensor", "int16": "Tensor", "int32": "Tensor", "int64": "Tensor",
    "uint8": "Tensor", "bool": "Tensor", "double": "Tensor",
    "float8_e4m3fn": "Tensor", "float8_e5m2": "Tensor",
}

# parameters that are scalars by convention even when the bench passes a bool/int
_SCALAR_TYPE_WORDS = {"bool": "bool", "int": "int", "float": "float", "str": "str",
                      "dim": "int", "optional": "float"}


def op_snake(op_name: str) -> str:
    return re.sub(r"^\d+_", "", op_name).lower()


def find_bench(op_name: str, base: Optional[pathlib.Path] = None) -> Tuple[pathlib.Path, pathlib.Path, str]:
    base = base or BASE
    if base.suffix == ".py" and base.is_file():
        # The caller supplied the operator's spec directly: no level tree to search. The level is
        # the directory the spec lives in, and the operator keeps its full benchmark name.
        return base, base.with_suffix(".json"), base.parent.name
    for lvl in ("level1", "level2", "level3", "level4", "level5"):
        py = base / "cann_bench" / lvl / f"{op_name}.py"
        if py.is_file():
            return py, py.with_suffix(".json"), lvl
    raise FileNotFoundError(f"bench spec not found for {op_name}")


_TORCH_TENSOR_ANN = {"torch.Tensor", "Tensor", "torch.tensor"}


def _returns_to_ctype(ann: Any) -> str:
    """Map a return annotation to the C++ return kind.

    14 of the official 60 return tuples (e.g. top_k -> (values, indices)), and
    getting this wrong is a hard compile error: the host file defines
    std::tuple<...> while ops.h declares at::Tensor. Union[Tensor, Tuple[...]]
    (unique) returns a single Tensor depending on a flag -- declared as Tensor.
    """
    if ann is None:
        return "Tensor"
    try:
        text = ast.unparse(ann).strip()
    except Exception:
        return "Tensor"
    # Union[A, Tuple[...]]: the runtime shape varies -> keep the scalar form.
    if text.startswith("Union[") or text.startswith("typing.Union["):
        inner = text[text.find("[") + 1:text.rfind("]")]
        if "Tuple[" in inner or "tuple[" in inner:
            return "Tensor"
    m = re.match(r"^(?:Tuple|tuple|typing\.Tuple)\s*\[(.*)\]$", text, re.S)
    if not m:
        return "Tensor"
    elems = [e.strip() for e in m.group(1).split(",") if e.strip()]
    if len(elems) <= 1:
        return "Tensor"
    def cpp_of(e: str) -> str:
        if e.endswith("Tensor"):
            return "at::Tensor"
        if e in ("int", "int64"):
            return "int64_t"
        if e in ("float", "float64"):
            return "double"
        if e == "bool":
            return "bool"
        return "at::Tensor"
    inner_types = ", ".join(cpp_of(e) for e in elems)
    return f"std::tuple<{inner_types}>"


def _ann_to_ctype(ann: Any) -> Optional[str]:
    """Map a Python annotation AST node to a schema type, or None if unknown.

    `list` (bare) is what the specs actually write for index/stride vectors, so it
    must map to `int[]`, not fall through to Tensor. Optional[Tensor] keeps the
    schema's nullable form (`Tensor?`) because the reference accepts None there.
    """
    if ann is None:
        return None
    try:
        text = ast.unparse(ann)
    except Exception:
        return None
    text = text.strip()
    optional = False
    m = re.match(r"^(?:Optional|typing\.Optional)\[(.+)\]$", text)
    if m:
        text = m.group(1).strip()
        optional = True
    # List[T] keeps T's element kind: List[torch.Tensor] is Tensor[], not an int list.
    m = re.match(r"^(?:list|List|typing\.List|Sequence|typing\.Sequence)\[(.+)\]$", text)
    if m:
        inner = _ann_to_ctype(ast.parse(m.group(1).strip(), mode="eval").body)
        if inner in ("Tensor", "Tensor?"):
            return "Tensor[]"
        return "int[]" if inner == "int" else "int[]"
    if text in ("list", "List", "sequence", "Sequence", "tuple", "Tuple"):
        return "int[]"
    base: Optional[str] = None
    if text in _TORCH_TENSOR_ANN or text.endswith("Tensor"):
        base = "Tensor"
    elif text == "bool":
        base = "bool"
    elif text in ("int", "int64"):
        base = "int"
    elif text in ("float", "float64", "double"):
        base = "float"
    elif text == "str":
        base = "str"
    if base == "Tensor" and optional:
        return "Tensor?"
    return base


def signature_from_callable(bench_py: pathlib.Path) -> Optional[Dict[str, Any]]:
    """Read the operator's own function definition: the authoritative signature.

    cann_bench specs define the reference op with full annotations, e.g.

        def rms_norm(x: torch.Tensor, gamma: torch.Tensor,
                     epsilon: float = 1e-06) -> torch.Tensor:

    That is strictly better than inferring types from parameter names, and it
    carries default values the JSON cases never show. Model.forward only wraps
    it, so the wrapper is the fallback, not the primary source.
    """
    try:
        tree = ast.parse(bench_py.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return None

    # The module-level function whose name matches the file (minus numeric prefix).
    stem = re.sub(r"^\d+_", "", bench_py.stem)
    candidates = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and (n.name == stem or n.name.lower() == stem.lower())]
    if not candidates:
        return None
    fn = candidates[0]
    if not fn.args.args:
        return None

    params: List[str] = []
    ctypes: List[str] = []
    defaults: Dict[str, Any] = {}
    n_defaults = len(fn.args.defaults)
    default_nodes = fn.args.defaults
    for i, a in enumerate(fn.args.args):
        ct = _ann_to_ctype(a.annotation)
        if ct is None:
            # un-annotated: fall back to name heuristic later
            ct = ""
        params.append(a.arg)
        ctypes.append(ct)
        pos = i - (len(fn.args.args) - n_defaults)
        if pos >= 0:
            try:
                defaults[a.arg] = ast.literal_eval(default_nodes[pos])
            except Exception:
                pass

    ret = _returns_to_ctype(fn.returns)
    return {"params": params, "ctypes": ctypes, "defaults": defaults, "returns": ret}


def forward_params(bench_py: pathlib.Path) -> Optional[Tuple[List[str], List[Any]]]:
    """Fallback: Model.forward's parameter names (no types available)."""
    try:
        tree = ast.parse(bench_py.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Model":
            for fn in node.body:
                if isinstance(fn, ast.FunctionDef) and fn.name == "forward":
                    args = [a.arg for a in fn.args.args if a.arg != "self"]
                    defaults: List[Any] = []
                    for d in fn.args.defaults:
                        try:
                            defaults.append(ast.literal_eval(d))
                        except Exception:
                            defaults.append(None)
                    if not args:
                        return None
                    return args, defaults
    return None


def case_dtypes(bench_json: pathlib.Path) -> List[str]:
    ds: set = set()
    if not bench_json.is_file():
        return []
    for line in bench_json.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue

        def walk(x: Any) -> None:
            if isinstance(x, dict):
                for k, v in x.items():
                    if k == "dtype" and isinstance(v, str):
                        ds.add(v)
                    else:
                        walk(v)
            elif isinstance(x, list):
                for i in x:
                    walk(i)

        walk(obj)
    return sorted(ds)


def _guess_ctype_from_name(name: str) -> str:
    lower = name.lower()
    if any(w in lower for w in ("dim", "axis", "keepdim", "index", "count", "num",
                                "size", "len", "layout", "mode", "groups", "stride",
                                "pad", "align", "ratio", "kernel", "dilation")):
        return "int"
    if any(w in lower for w in ("eps", "epsilon", "scale", "alpha", "beta_val",
                                "clip", "thresh", "value", "rate")):
        return "float"
    if "mode" in lower or "str" in lower:
        return "str"
    return "Tensor"


def _render_schema_arg(name: str, ctype: str, default: Any) -> str:
    """One schema argument.

    Scalar defaults are DROPPED across the board. Torch schema rejected plain
    int defaults outright ("invalid numeric default value" abort at wheel-load,
    6 ops died on it overnight), and no agent-passed kernel carries ANY scalar
    default — positional call sites pass everything explicitly. Dropping them
    all is the conservative choice that matches the known-good format.
    """
    if ctype == "str":
        return f"str {name}"
    return f"{ctype} {name}"


def build_signature(op_name: str, base: Optional[pathlib.Path] = None
                    ) -> Optional[Dict[str, Any]]:
    """Derive everything the boilerplate needs, or None if underivable."""
    bench_py, bench_json, level = find_bench(op_name, base)
    if bench_py.stem != op_name:
        # Called with the bare snake name for a spec path: the comments carry the full name.
        op_name = bench_py.stem
    authoritative = signature_from_callable(bench_py)

    if authoritative is not None:
        params = authoritative["params"]
        defaults = authoritative["defaults"]
        ctypes = []
        for p, c in zip(params, authoritative["ctypes"]):
            ct = c or _guess_ctype_from_name(p)
            # A `Tensor` annotated `= None` is nullable in practice, even though
            # the spec does not write Optional: the reference guards with
            # `if mask is not None`, and the cases pass null. Emitting a
            # non-nullable schema would make the binding reject those calls.
            if ct == "Tensor" and p in defaults and defaults[p] is None:
                ct = "Tensor?"
            ctypes.append(ct)
        returns = authoritative["returns"]
        source = "callable-annotations"
    else:
        got = forward_params(bench_py)
        if got is None:
            return None
        params, defaults_list = got
        ctypes = [_guess_ctype_from_name(p) for p in params]
        defaults = {}
        if defaults_list:
            for name, val in zip(params[len(params) - len(defaults_list):], defaults_list):
                defaults[name] = val
        returns = "Tensor"
        source = "model-forward-fallback"

    snake = op_snake(op_name)
    title = re.sub(r"^\d+_", "", op_name)
    schema_args = [_render_schema_arg(p, c, defaults.get(p, _MISSING))
                   for p, c in zip(params, ctypes)]
    return {
        "op_name": op_name,
        "snake": snake,
        "title": title,
        "level": level,
        "params": params,
        "ctypes": ctypes,
        "returns": returns,
        "schema_args": schema_args,
        "dtypes": case_dtypes(bench_json),
        "source": source,
    }


class _Missing:
    def __repr__(self) -> str:
        return "<no-default>"


_MISSING = _Missing()


def render_ops_h(sig: Dict[str, Any]) -> str:
    """kernel/ops.h -- declaration only. Deterministic from the signature."""
    snake = sig["snake"]
    decls = []
    for name, ctype in zip(sig["params"], sig["ctypes"]):
        if ctype == "Tensor":
            decls.append(f"const at::Tensor &{name}")
        elif ctype == "Tensor?":
            decls.append(f"const std::optional<at::Tensor> &{name}")
        elif ctype == "Tensor[]":
            decls.append(f"at::TensorList {name}")
        elif ctype == "int[]":
            decls.append(f"c10::IntArrayRef {name}")
        elif ctype == "int":
            decls.append(f"int64_t {name}")
        elif ctype == "float":
            decls.append(f"double {name}")
        elif ctype == "bool":
            decls.append(f"bool {name}")
        elif ctype == "str":
            decls.append(f"std::string {name}")
        else:
            decls.append(f"const at::Tensor &{name}")
    r = sig.get("returns") or "Tensor"
    if r.startswith("std::tuple<"):
        ret = r
    elif r == "Tensor[]":
        ret = "std::vector<at::Tensor>"
    else:
        ret = "at::Tensor"
    return f"""#ifndef {snake.upper()}_OPS_H
#define {snake.upper()}_OPS_H

// Generated by scaffold.py from the bench spec -- do not hand-edit.
// Operator: {sig['op_name']} ({sig['title']}, {sig['level']})
// Signature source: {sig['source']}

#include <torch/extension.h>
#include <optional>
#include <string>
#include <vector>

namespace ascend_kernel {{

{ret} {snake}({', '.join(decls)});

}}  // namespace ascend_kernel

#endif  // {snake.upper()}_OPS_H
"""


def render_register(sig: Dict[str, Any]) -> str:
    """kernel/register.cpp -- schema string + impl binding, derived from the same signature."""
    snake = sig["snake"]
    schema = ", ".join(sig["schema_args"])
    # Schema return: a C++ tuple maps to a parenthesised schema list.
    r = sig.get("returns") or "Tensor"
    if r.startswith("std::tuple<"):
        inner = r[len("std::tuple<"):-1]
        n = len([e for e in inner.split(",") if e.strip()])
        ret = "(" + ", ".join(["Tensor"] * n) + ")"
    elif r == "Tensor[]":
        ret = "Tensor[]"
    else:
        ret = "Tensor"
    return f"""// Generated by scaffold.py from the bench spec -- do not hand-edit.
// Registers torch.ops.npu.{snake} -> ascend_kernel::{snake} (PrivateUse1 / NPU).
// Operator: {sig['op_name']} ({sig['title']}, {sig['level']})
// Signature source: {sig['source']}

#include <torch/extension.h>
#include <torch/library.h>

#include "ops.h"

namespace {{

TORCH_LIBRARY_FRAGMENT(npu, m)
{{
    m.def("{snake}({schema}) -> {ret}");
}}

TORCH_LIBRARY_IMPL(npu, PrivateUse1, m)
{{
    m.impl("{snake}", TORCH_FN(ascend_kernel::{snake}));
}}

}}  // namespace
"""


def render_scaffold(op_name: str, base: Optional[pathlib.Path] = None
                     ) -> Optional[Dict[str, str]]:
    """Both boilerplate files, keyed by their bundle-relative path."""
    sig = build_signature(op_name, base)
    if sig is None:
        return None
    return {"kernel/ops.h": render_ops_h(sig), "kernel/register.cpp": render_register(sig)}
