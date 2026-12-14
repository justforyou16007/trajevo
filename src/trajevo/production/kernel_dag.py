"""Static PyTorch computation DAG extraction and structural similarity deduplication.

Runs locally on the host (pure Python `ast`, zero PyTorch/NPU dependency) BEFORE LLM hardware
screening so duplicate or near-duplicate benchmark operators are collapsed in milliseconds without
spending LLM calls or NPU sandbox budget.

How it works:
1. Parses `class Model(nn.Module)` from `<id>_<Name>.py`:
   - Inspects `__init__` to map `self.<attr>` submodules (including `nn.Sequential`) to canonical
     op names (`nn.ReLU` -> `relu`, `nn.Conv2d` -> `conv2d`, `nn.LayerNorm` -> `layer_norm`, ...).
   - Traverses `forward(...)` (inlining simple helper methods/functions with a recursion guard) to
     build a directed dataflow graph `(nodes, edges)` over normalized PyTorch/tensor ops.
2. Summarises each DAG into a weighted structural feature multiset:
   - Compute node op multiset (`op`);
   - Directed edges (`src_op -> dst_op`, including `INPUT -> op` and `op -> RETURN`);
   - 1-hop Weisfeiler-Lehman local neighborhoods `(op, sorted(in_ops), sorted(out_ops))`.
3. Computes weighted Jaccard similarity in `[0.0, 1.0]`:
   - Equivalent ops written differently (`F.relu(x)` vs `torch.relu(x)` vs `nn.ReLU()(x)`) -> `1.0`.
   - Distinct single ops (`relu` vs `sigmoid`) -> `0.0`.
   - Reordered fusions (`silu(a) * b` vs `silu(a * b)`) -> low similarity (`~0.23`), not merged.
"""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
import hashlib
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from trajevo.production.kernel import Operator

# Pure device/layout/autograd calls that do not represent arithmetic computation.
_PASSTHROUGH_METHODS = frozenset({
    "contiguous",
    "detach",
    "clone",
    "npu",
    "cuda",
    "cpu",
    "requires_grad_",
    "pin_memory",
    "share_memory_",
})

# Dtype-casting method names normalized to `cast`.
_CAST_METHODS = frozenset({
    "half",
    "float",
    "double",
    "bfloat16",
    "bool",
    "int",
    "long",
    "short",
    "char",
    "byte",
    "type",
    "type_as",
})

_DTYPE_HINTS = (
    "float16", "float32", "float64", "bfloat16", "fp16", "fp32", "bf16", "fp8",
    "float8", "int8", "int16", "int32", "int64", "uint8", "bool", "half", "double",
)

# Canonical aliases so functionally identical PyTorch APIs (including CamelCase `nn.*` acronyms
# such as `ReLU` -> `re_lu`, `SiLU` -> `si_lu`, `LeakyReLU` -> `leaky_re_lu`) map to one op label.
_OP_ALIASES: dict[str, str] = {
    "re_lu": "relu",
    "re_lu6": "relu6",
    "si_lu": "silu",
    "ge_lu": "gelu",
    "leaky_re_lu": "leaky_relu",
    "p_re_lu": "prelu",
    "r_re_lu": "rrelu",
    "swi_glu": "swiglu",
    "soft_max": "softmax",
    "log_soft_max": "log_softmax",
    "true_divide": "div",
    "divide": "div",
    "multiply": "mul",
    "subtract": "sub",
    "mm": "matmul",
    "bmm": "matmul",
    "mv": "matmul",
    "view": "reshape",
    "concat": "cat",
    "concatenate": "cat",
    "permute": "transpose",
    "t": "transpose",
    "absolute": "abs",
    "negative": "neg",
    "power": "pow",
    "greater": "gt",
    "greater_equal": "ge",
    "less": "lt",
    "less_equal": "le",
    "equal": "eq",
    "not_equal": "ne",
    "clip": "clamp",
    "swish": "silu",
    "leaky_relu": "leaky_relu",
    "batch_norm1d": "batch_norm",
    "batch_norm2d": "batch_norm",
    "batch_norm3d": "batch_norm",
    "instance_norm1d": "instance_norm",
    "instance_norm2d": "instance_norm",
    "instance_norm3d": "instance_norm",
    "dropout1d": "dropout",
    "dropout2d": "dropout",
    "dropout3d": "dropout",
}

_BINOP_NAMES: dict[type[ast.operator], str] = {
    ast.Add: "add",
    ast.Sub: "sub",
    ast.Mult: "mul",
    ast.Div: "div",
    ast.FloorDiv: "floor_div",
    ast.Mod: "remainder",
    ast.Pow: "pow",
    ast.MatMult: "matmul",
    ast.BitAnd: "bitwise_and",
    ast.BitOr: "bitwise_or",
    ast.BitXor: "bitwise_xor",
    ast.LShift: "bitwise_left_shift",
    ast.RShift: "bitwise_right_shift",
}

_UNARYOP_NAMES: dict[type[ast.unaryop], str] = {
    ast.USub: "neg",
    ast.UAdd: "pos",
    ast.Invert: "bitwise_not",
    ast.Not: "logical_not",
}

_CMPOP_NAMES: dict[type[ast.cmpop], str] = {
    ast.Eq: "eq",
    ast.NotEq: "ne",
    ast.Lt: "lt",
    ast.LtE: "le",
    ast.Gt: "gt",
    ast.GtE: "ge",
}

_CAMEL_RE_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_RE_2 = re.compile(r"([a-z0-9])([A-Z])")


def _camel_to_snake(name: str) -> str:
    s1 = _CAMEL_RE_1.sub(r"\1_\2", name)
    return _CAMEL_RE_2.sub(r"\1_\2", s1).lower()


def canonicalize_op(raw: str) -> str:
    """Normalize a PyTorch function, method, or `nn.Module` class name to a canonical op token."""
    name = raw.strip()
    if not name:
        return "unknown"
    # Strip module/namespace prefixes (`torch.nn.functional.relu`, `torch.ops.aten.add`, `F.silu`).
    if "." in name:
        name = name.rsplit(".", 1)[-1]
    # Convert CamelCase `nn.Module` names (`LayerNorm`, `RMSNorm`, `Conv2d`, `ReLU`).
    if any(ch.isupper() for ch in name):
        name = _camel_to_snake(name)
    # Strip trailing inplace underscore (`relu_` -> `relu`, `add_` -> `add`).
    if len(name) > 1 and name.endswith("_"):
        name = name[:-1]
    # Strip Ascend/NPU prefix (`npu_rms_norm` -> `rms_norm`).
    if name.startswith("npu_") and len(name) > 4:
        name = name[4:]
    return _OP_ALIASES.get(name, name)


@dataclass(frozen=True)
class OperatorDAG:
    """Normalized static computation DAG extracted from a PyTorch reference `Model`."""

    nodes: tuple[tuple[int, str], ...]        # (node_id, canonical_op)
    edges: tuple[tuple[int, int], ...]        # (src_id, dst_id)
    compute_ops: tuple[str, ...]              # ordered compute op names (excluding INPUT/RETURN)
    features: Counter[str]                    # structural feature multiset for Jaccard similarity
    signature: str                            # short hash of canonical structural features
    summary: str                              # human-readable op chain summary

    @property
    def is_empty(self) -> bool:
        return len(self.compute_ops) == 0


def _dotted_name(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _is_dtype_cast_call(call: ast.Call) -> bool:
    """Distinguish `x.to(torch.float16)` / `x.to(dtype=...)` from device-only `x.to(device)`."""
    for kw in call.keywords:
        if kw.arg == "dtype":
            return True
    for arg in call.args:
        text = ast.unparse(arg).lower() if hasattr(ast, "unparse") else ""
        if any(hint in text for hint in _DTYPE_HINTS):
            return True
    return False


class _DagBuilder:
    def __init__(
        self,
        module_attrs: dict[str, list[str]],
        methods: dict[str, ast.FunctionDef],
        functions: dict[str, ast.FunctionDef],
    ) -> None:
        self.module_attrs = module_attrs
        self.methods = methods
        self.functions = functions
        self.nodes: list[tuple[int, str]] = []
        self.edges: set[tuple[int, int]] = set()
        self._inline_depth = 0

    def add_node(self, op: str, inputs: list[int] | None = None) -> int:
        nid = len(self.nodes)
        self.nodes.append((nid, op))
        for src in inputs or ():
            if 0 <= src < nid:
                self.edges.add((src, nid))
        return nid

    def _eval_seq(self, ops: list[str], inputs: list[int]) -> list[int]:
        cur = list(inputs)
        for op in ops:
            nid = self.add_node(op, cur)
            cur = [nid]
        return cur

    def _collect_args(self, call: ast.Call, env: dict[str, list[int]]) -> list[int]:
        refs: list[int] = []
        for arg in call.args:
            if isinstance(arg, ast.Starred):
                refs.extend(self.eval_expr(arg.value, env))
            else:
                refs.extend(self.eval_expr(arg, env))
        for kw in call.keywords:
            refs.extend(self.eval_expr(kw.value, env))
        return refs

    def _inline_fn(
        self,
        fn: ast.FunctionDef,
        arg_nodes: list[list[int]],
        skip_self: bool,
    ) -> list[int]:
        if self._inline_depth >= 4:
            return []
        self._inline_depth += 1
        try:
            sub_env: dict[str, list[int]] = {}
            params = fn.args.args[1:] if (skip_self and fn.args.args) else fn.args.args
            for idx, param in enumerate(params):
                if idx < len(arg_nodes):
                    sub_env[param.arg] = list(arg_nodes[idx])
            ret_nodes = self.exec_block(fn.body, sub_env)
            return ret_nodes
        finally:
            self._inline_depth -= 1

    def eval_expr(self, expr: ast.AST | None, env: dict[str, list[int]]) -> list[int]:
        if expr is None:
            return []
        if isinstance(expr, ast.Name):
            return list(env.get(expr.id, ()))
        if isinstance(expr, ast.Constant):
            return []
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            out: list[int] = []
            for elt in expr.elts:
                out.extend(self.eval_expr(elt, env))
            return out
        if isinstance(expr, ast.Dict):
            out = []
            for v in expr.values:
                out.extend(self.eval_expr(v, env))
            return out
        if isinstance(expr, ast.BinOp):
            op = _BINOP_NAMES.get(type(expr.op))
            inps = self.eval_expr(expr.left, env) + self.eval_expr(expr.right, env)
            if op and inps:
                return [self.add_node(op, inps)]
            return inps
        if isinstance(expr, ast.UnaryOp):
            op = _UNARYOP_NAMES.get(type(expr.op))
            inps = self.eval_expr(expr.operand, env)
            if op and inps:
                return [self.add_node(op, inps)]
            return inps
        if isinstance(expr, ast.Compare):
            cur = self.eval_expr(expr.left, env)
            for cmp_op, comparator in zip(expr.ops, expr.comparators):
                rhs = self.eval_expr(comparator, env)
                op_name = _CMPOP_NAMES.get(type(cmp_op))
                if op_name and (cur or rhs):
                    cur = [self.add_node(op_name, cur + rhs)]
                else:
                    cur = cur + rhs
            return cur
        if isinstance(expr, ast.BoolOp):
            op_name = "logical_and" if isinstance(expr.op, ast.And) else "logical_or"
            inps = []
            for v in expr.values:
                inps.extend(self.eval_expr(v, env))
            return [self.add_node(op_name, inps)] if inps else []
        if isinstance(expr, ast.IfExp):
            cond = self.eval_expr(expr.test, env)
            body = self.eval_expr(expr.body, env)
            orelse = self.eval_expr(expr.orelse, env)
            if cond and (body or orelse):
                return [self.add_node("where", cond + body + orelse)]
            return body + orelse
        if isinstance(expr, ast.Subscript):
            base = self.eval_expr(expr.value, env)
            idx = self.eval_expr(expr.slice, env)
            if base:
                return [self.add_node("slice", base + idx)]
            return idx
        if isinstance(expr, ast.Slice):
            return (
                self.eval_expr(expr.lower, env)
                + self.eval_expr(expr.upper, env)
                + self.eval_expr(expr.step, env)
            )
        if isinstance(expr, ast.Attribute):
            # Tensor property access like `x.T` or `x.shape`
            if expr.attr == "T":
                base = self.eval_expr(expr.value, env)
                return [self.add_node("transpose", base)] if base else []
            if expr.attr in ("shape", "dtype", "device", "ndim"):
                return []
            return self.eval_expr(expr.value, env)
        if isinstance(expr, ast.Call):
            return self._eval_call(expr, env)
        return []

    def _eval_call(self, call: ast.Call, env: dict[str, list[int]]) -> list[int]:
        dotted = _dotted_name(call.func)
        args_refs = self._collect_args(call, env)

        # 1. `self.<attr>(...)`: either a registered submodule or a helper method on `Model`.
        if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name) and call.func.value.id == "self":
            attr = call.func.attr
            if attr in self.module_attrs:
                return self._eval_seq(self.module_attrs[attr], args_refs)
            if attr in self.methods:
                per_arg = [self.eval_expr(a, env) for a in call.args]
                inlined = self._inline_fn(self.methods[attr], per_arg, skip_self=True)
                if inlined:
                    return inlined
            return [self.add_node(canonicalize_op(attr), args_refs)] if args_refs else []

        # 2. Direct call to a module-level helper function defined in the same file.
        if isinstance(call.func, ast.Name) and call.func.id in self.functions:
            per_arg = [self.eval_expr(a, env) for a in call.args]
            inlined = self._inline_fn(self.functions[call.func.id], per_arg, skip_self=False)
            if inlined:
                return inlined

        # 3. Module/library function call (`torch.relu`, `F.silu`, `torch.ops.aten.add`, `math.sqrt`).
        if dotted and dotted.split(".", 1)[0] in ("torch", "F", "nn", "torch_npu", "math"):
            # Ignore pure metadata helpers (`torch.Size`, `torch.device`, `torch.no_grad`).
            leaf = dotted.rsplit(".", 1)[-1]
            if leaf in ("device", "Size", "no_grad", "is_tensor", "numel"):
                return args_refs
            op = canonicalize_op(dotted)
            return [self.add_node(op, args_refs)]

        # 4. Tensor method call (`x.relu()`, `x.sum(dim=-1)`, `x.to(torch.float16)`, `(a + b).mean()`).
        if isinstance(call.func, ast.Attribute):
            method = call.func.attr
            recv = self.eval_expr(call.func.value, env)
            if method in ("size", "dim", "numel", "item", "tolist", "is_contiguous", "stride"):
                return []
            if method in _PASSTHROUGH_METHODS:
                return recv
            if method == "to":
                if _is_dtype_cast_call(call) and recv:
                    return [self.add_node("cast", recv)]
                return recv
            if method in _CAST_METHODS:
                return [self.add_node("cast", recv)] if recv else []
            # Skip Python container methods like `list.append`
            if method in ("append", "extend", "keys", "values", "items", "get"):
                return recv + args_refs
            op = canonicalize_op(method)
            all_inps = recv + args_refs
            if all_inps:
                return [self.add_node(op, all_inps)]
            return []

        # 5. Builtin or unknown function call (`abs(x)`, `max(a, b)`, `super()`).
        if isinstance(call.func, ast.Name):
            fn_name = call.func.id
            if fn_name in ("len", "range", "int", "float", "bool", "tuple", "list", "dict", "isinstance", "super", "print"):
                return []
            if args_refs:
                return [self.add_node(canonicalize_op(fn_name), args_refs)]
        return args_refs

    def _bind_target(self, target: ast.AST, node_ids: list[int], env: dict[str, list[int]]) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = list(node_ids)
        elif isinstance(target, (ast.Tuple, ast.List)):
            # Handle `a, b = torch.chunk(x, 2)` (single op feeds each unpacked variable)
            # or `a, b = expr1, expr2` (1-to-1 binding when lengths match).
            if len(node_ids) == len(target.elts):
                for elt, nid in zip(target.elts, node_ids):
                    self._bind_target(elt, [nid], env)
            else:
                for elt in target.elts:
                    self._bind_target(elt, node_ids, env)

    def exec_block(self, stmts: list[ast.stmt], env: dict[str, list[int]]) -> list[int]:
        returned: list[int] = []
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                vals = self.eval_expr(stmt.value, env)
                for target in stmt.targets:
                    self._bind_target(target, vals, env)
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                vals = self.eval_expr(stmt.value, env)
                self._bind_target(stmt.target, vals, env)
            elif isinstance(stmt, ast.AugAssign):
                lhs = self.eval_expr(stmt.target, env)
                rhs = self.eval_expr(stmt.value, env)
                op = _BINOP_NAMES.get(type(stmt.op))
                res = [self.add_node(op, lhs + rhs)] if (op and (lhs or rhs)) else (lhs + rhs)
                self._bind_target(stmt.target, res, env)
            elif isinstance(stmt, ast.Return):
                returned.extend(self.eval_expr(stmt.value, env))
            elif isinstance(stmt, ast.Expr):
                self.eval_expr(stmt.value, env)
            elif isinstance(stmt, ast.If):
                env_then = {k: list(v) for k, v in env.items()}
                env_else = {k: list(v) for k, v in env.items()}
                returned.extend(self.exec_block(stmt.body, env_then))
                returned.extend(self.exec_block(stmt.orelse, env_else))
                # Merge bindings from both branches so downstream statements see all dependencies.
                for key in set(env_then) | set(env_else):
                    merged = list(dict.fromkeys(env_then.get(key, []) + env_else.get(key, [])))
                    if merged:
                        env[key] = merged
            elif isinstance(stmt, (ast.For, ast.While)):
                returned.extend(self.exec_block(stmt.body, env))
            elif isinstance(stmt, ast.With):
                returned.extend(self.exec_block(stmt.body, env))
            elif isinstance(stmt, ast.Try):
                returned.extend(self.exec_block(stmt.body, env))
        return returned


def _extract_module_attrs(init_fn: ast.FunctionDef | None) -> dict[str, list[str]]:
    """Inspect `Model.__init__` to map `self.<attr>` -> canonical op sequence."""
    mapping: dict[str, list[str]] = {}
    if init_fn is None:
        return mapping

    def _ops_from_call(call: ast.Call) -> list[str]:
        dotted = _dotted_name(call.func) or ""
        leaf = dotted.rsplit(".", 1)[-1] if dotted else ""
        if leaf == "Sequential":
            seq: list[str] = []
            for arg in call.args:
                if isinstance(arg, ast.Call):
                    seq.extend(_ops_from_call(arg))
            return seq
        if leaf and (dotted.startswith(("nn.", "torch.nn.")) or leaf[0].isupper()):
            return [canonicalize_op(leaf)]
        return []

    for stmt in ast.walk(init_fn):
        if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            ops = _ops_from_call(stmt.value)
            if not ops:
                continue
            for target in stmt.targets:
                if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                    mapping[target.attr] = ops
    return mapping


def _find_model_class(tree: ast.Module) -> ast.ClassDef | None:
    fallback: ast.ClassDef | None = None
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name == "Model":
                return node
            if fallback is None:
                fallback = node
    return fallback


def _build_features(nodes: list[tuple[int, str]], edges: set[tuple[int, int]]) -> tuple[tuple[str, ...], Counter[str]]:
    """Build weighted structural features (node ops + directed edges + 1-hop WL neighborhoods)
    strictly anchored on compute nodes so distinct single-op models have 0.0 overlap."""
    op_by_id = {nid: op for nid, op in nodes}
    compute_ids = [nid for nid, op in nodes if op not in ("INPUT", "RETURN")]
    compute_set = set(compute_ids)
    compute_ops = tuple(op_by_id[nid] for nid in compute_ids)
    features: Counter[str] = Counter()
    if not compute_ids:
        return compute_ops, features

    in_neighbors: dict[int, list[str]] = {nid: [] for nid in compute_ids}
    out_neighbors: dict[int, list[str]] = {nid: [] for nid in compute_ids}

    for src, dst in edges:
        src_op = op_by_id.get(src)
        dst_op = op_by_id.get(dst)
        if src_op is None or dst_op is None:
            continue
        if src in compute_set or dst in compute_set:
            features[f"edge:{src_op}->{dst_op}"] += 1
        if dst in compute_set:
            in_neighbors[dst].append(src_op)
        if src in compute_set:
            out_neighbors[src].append(dst_op)

    for nid in compute_ids:
        op = op_by_id[nid]
        features[f"op:{op}"] += 1
        in_sig = ",".join(sorted(in_neighbors[nid]))
        out_sig = ",".join(sorted(out_neighbors[nid]))
        features[f"wl1:{op}|in=[{in_sig}]|out=[{out_sig}]"] += 1

    return compute_ops, features


def extract_dag(source: str) -> OperatorDAG:
    """Extract a normalized static computation DAG from a PyTorch reference `.py` source string."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return OperatorDAG(nodes=(), edges=(), compute_ops=(), features=Counter(), signature="empty", summary="(parse_error)")

    functions = {
        node.name: node for node in tree.body
        if isinstance(node, ast.FunctionDef)
    }
    model_cls = _find_model_class(tree)
    methods: dict[str, ast.FunctionDef] = {}
    init_fn: ast.FunctionDef | None = None
    forward_fn: ast.FunctionDef | None = None

    if model_cls is not None:
        for item in model_cls.body:
            if isinstance(item, ast.FunctionDef):
                methods[item.name] = item
                if item.name == "__init__":
                    init_fn = item
                elif item.name == "forward":
                    forward_fn = item
    if forward_fn is None:
        forward_fn = functions.get("forward")
    if forward_fn is None:
        return OperatorDAG(nodes=(), edges=(), compute_ops=(), features=Counter(), signature="empty", summary="(no_forward)")

    module_attrs = _extract_module_attrs(init_fn)
    builder = _DagBuilder(module_attrs=module_attrs, methods=methods, functions=functions)

    env: dict[str, list[int]] = {}
    params = forward_fn.args.args[1:] if (model_cls is not None and forward_fn.args.args) else forward_fn.args.args
    for param in params:
        nid = builder.add_node("INPUT")
        env[param.arg] = [nid]
    if forward_fn.args.vararg is not None:
        nid = builder.add_node("INPUT")
        env[forward_fn.args.vararg.arg] = [nid]

    returned = builder.exec_block(forward_fn.body, env)
    if returned:
        builder.add_node("RETURN", returned)

    compute_ops, features = _build_features(builder.nodes, builder.edges)
    sig_payload = "\n".join(f"{k}={v}" for k, v in sorted(features.items()))
    signature = hashlib.sha256(sig_payload.encode("utf-8")).hexdigest()[:12] if features else "empty"
    summary = " -> ".join(compute_ops[:12]) + (" -> ..." if len(compute_ops) > 12 else "") if compute_ops else "(empty)"
    return OperatorDAG(
        nodes=tuple(builder.nodes),
        edges=tuple(sorted(builder.edges)),
        compute_ops=compute_ops,
        features=features,
        signature=signature,
        summary=summary,
    )


def dag_similarity(a: OperatorDAG, b: OperatorDAG) -> float:
    """Weighted multiset Jaccard similarity in `[0.0, 1.0]` between two operator computation DAGs."""
    if a.is_empty or b.is_empty:
        return 0.0
    keys = set(a.features) | set(b.features)
    if not keys:
        return 0.0
    inter = sum(min(a.features[k], b.features[k]) for k in keys)
    union = sum(max(a.features[k], b.features[k]) for k in keys)
    return (inter / union) if union > 0 else 0.0


def dedup_operators(
    operators: list[Operator],
    threshold: float = 0.85,
) -> tuple[list[Operator], list[dict], dict[str, OperatorDAG], dict[str, list[tuple[Operator, float]]]]:
    """Deduplicate candidate operators by reference PyTorch DAG similarity.

    Preserves input order: the first operator in each similarity cluster is kept as the cluster
    representative; any subsequent operator with `dag_similarity(op, rep) >= threshold` is filtered
    out with `category="dag_duplicate"`.

    Returns `(kept_reps, duplicate_reports, dags_by_name, duplicates_by_rep)`.
    """
    dags: dict[str, OperatorDAG] = {}
    for op in operators:
        source = op.reference.read_text(encoding="utf-8", errors="replace")
        dags[op.name] = extract_dag(source)

    if threshold <= 0:
        return list(operators), [], dags, {op.name: [] for op in operators}

    kept: list[Operator] = []
    duplicate_reports: list[dict] = []
    duplicates_by_rep: dict[str, list[tuple[Operator, float]]] = {}

    for op in operators:
        op_dag = dags[op.name]
        best_rep: Operator | None = None
        best_sim = 0.0
        if not op_dag.is_empty:
            for rep in kept:
                sim = dag_similarity(op_dag, dags[rep.name])
                if sim > best_sim:
                    best_sim = sim
                    best_rep = rep
        if best_rep is not None and best_sim >= threshold:
            duplicates_by_rep[best_rep.name].append((op, best_sim))
            duplicate_reports.append({
                "operator": op.name,
                "stage": "dag_dedup",
                "graded": True,
                "keep": False,
                "category": "dag_duplicate",
                "duplicate_of": best_rep.name,
                "similarity": round(best_sim, 4),
                "dag": op_dag.summary,
                "dag_signature": op_dag.signature,
                "cached": False,
                "reason": (
                    f"PyTorch reference DAG matches {best_rep.name} "
                    f"(similarity={best_sim:.3f} >= {threshold:.2f}, ops: {op_dag.summary})"
                ),
            })
        else:
            kept.append(op)
            duplicates_by_rep[op.name] = []

    return kept, duplicate_reports, dags, duplicates_by_rep
