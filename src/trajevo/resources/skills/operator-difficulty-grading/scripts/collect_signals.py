#!/usr/bin/env python3
"""Collect structural signals for operator difficulty grading (read-only, stdlib only).

Usage:
    python collect_signals.py <operator_dir> [--pretty]
    python collect_signals.py <reference.py>

The script never executes the operator's reference code: it only reads files and parses
Python with `ast`. It emits *evidence and heuristic hints*, not a final L1-L5 level; the
decision remains with the rubric in SKILL.md.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

DTYPE_RE = re.compile(
    r"\b(float16|bfloat16|float32|float64|float8_e4m3fn|float8_e5m2|"
    r"int8|uint8|int16|int32|int64|bool)\b"
)

ELEMENTWISE = {
    "add", "sub", "mul", "div", "true_divide", "pow", "sqrt", "rsqrt", "abs", "neg",
    "exp", "exp2", "log", "log2", "log10", "sin", "cos", "tan", "tanh", "sigmoid",
    "silu", "swish", "relu", "gelu", "elu", "celu", "leaky_relu", "softplus",
    "floor", "ceil", "round", "trunc", "sign", "clamp", "clip", "where",
    "maximum", "minimum", "erf", "reciprocal", "square", "addcmul", "addcdiv",
    "mish", "hardswish", "hardsigmoid",
}
REDUCTION = {
    "sum", "mean", "max", "min", "amax", "amin", "argmax", "argmin", "prod",
    "logsumexp", "norm", "vector_norm", "cumsum", "cummin", "cumprod", "std", "var",
    "count_nonzero", "any", "all",
}
INDEXING = {
    "gather", "scatter", "scatter_", "scatter_add", "scatter_add_", "scatter_reduce",
    "scatter_reduce_", "index_select", "index_put", "index_put_", "take_along_dim",
    "topk", "sort", "argsort", "unique", "unique_consecutive", "nonzero",
    "masked_select", "bincount", "embedding", "embedding_bag", "searchsorted",
    "roll", "flip", "triu", "tril", "gather_nd",
}
CONTRACTION = {
    "matmul", "mm", "bmm", "addmm", "einsum", "linear", "conv1d", "conv2d", "conv3d",
    "conv_transpose1d", "conv_transpose2d", "conv_transpose3d", "unfold", "fold",
    "avg_pool1d", "avg_pool2d", "max_pool1d", "max_pool2d", "max_pool3d",
    "adaptive_avg_pool2d", "mv", "outer", "baddbmm", "scaled_dot_product_attention",
}
SPATIAL = {"roi_align", "grid_sample"}
FFT = {"fft", "fft2", "fftn", "ifft", "ifft2", "ifftn", "rfft", "irfft", "rfftn", "irfftn"}

DESC_PATTERNS = {
    "fusion": r"融合|fuse|fused|合并为|熔成",
    "attention": r"缩放点积(?:注意力|attention)|qk\^?t|flash\s*attention|multi[- ]?head\s*attention|分组查询注意力|\bgqa\b|\bmla\b|attention\s*(?:score|反向|forward|前向|计算)|注意力.*(?:点积|矩阵|score)",
    "softmax_online": r"在线\s*softmax|online\s*softmax|不落盘|streaming\s*softmax|运行最大|running\s*max",
    "recurrence": r"时间步(?:状态|递推|依赖|递归|扫描)|时间维.*(?:递推|递归|依赖)|递推|递归|跨\s*token|跨块|逐块|串行|chunk[-_ ]?wise|prefix\s*scan|扫描|\bh_t\b|\bh_\{t-1\}",
    "matrix_state": r"矩阵状态|快权重|fast[- ]?weight|rank[- ]?1\s*(?:状态|更新|update|state)|delta\s*(?:rule|attention)|muon|newton[-–]schulz|状态是.*矩阵",
    "data_control": r"解释器|\b指令\b|\bisa\b|程序即数据|控制流由数据|opcode|译码|虚拟机|\bvm\b|\binstruction\b",
    "persistent_perf": r"megakernel|持久化\s*(?:kernel|解释器|执行)|硬件下界|正确\s*[≠!=]\s*快|朴素.*baseline|2\s*倍难度",
    "quant": r"量化|反量化|dequant|\bfp4\b|\bfp8\b|\be8m0\b|per[- ]token|per[- ]channel|mxscale|int8",
    "sorting_select": r"排序|top[-_ ]?k|去重|\bunique\b|非极大值抑制|\bnms\b|可变长度|输出长度|贪心|argmax|arg_max",
    "hash_state": r"哈希表|hash\s*table|first[- ]insert|slot\s*级|桶|bucket|占用标记",
    "layout": r"布局|layout|permute|转置|transpose|stride|掩码|mask|分页|paged|重排|routing|路由",
    "conv": r"卷积|dilation|膨胀|\bconv[123]d\b",
    "spatial": r"\broi\b|roi_align|grid_?sampl",
    "multi_dim": r"\dD|多维|多轴|任意维|张量阶|5D|4D|3D",
    "reduction": r"归约|求和|求最大|最大值索引|\bmean\b|\bsum\b|argmax|arg_min|arg_max",
    "index": r"gather|scatter|indices|查找|查表|embedding|索引(?:张量|值|查找)",
    "backward": r"反向|梯度|backward|\bgrad\b",
    "state_cache": r"缓存|cache|状态|\bstate\b|末态|初态|inplace|conv_state",
    "fft": r"\bfft\b|rfft|irfft|蝶形|位逆序|频域",
    "sparse": r"稀疏注意力|稀疏索引|sparse\s*(?:attention|flash|lightning|indices|indexer)|sparse_?indices|top[- ]?k\s*(?:稀疏|索引)",
    "precision": r"\bfp32\b|\bfloat32\b|精度|饱和|数值稳定",
    "tiling": r"tiling|分块|切块|多核|尾块|对齐|pipeline|流水",
}

STATE_KEYWORDS = re.compile(
    r"\b(initial_state|final_state|conv_state|conv_states|state|h0|c0|weight_ih|"
    r"weight_hh|chunk_size|update_first|program|init_regs|opcode|instruction|decode|"
    r"slot_mapping|group_list|segment_ids|sparse_indices|sparseIndices|topk_index)\b"
)


def read_text(path: Path | None) -> str:
    if not path or not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def find_level_in_path(path: Path) -> str:
    for part in [path.name, *[p.name for p in path.parents]]:
        m = re.fullmatch(r"level[_-]?([1-5])", part, re.I)
        if m:
            return f"L{m.group(1)}"
    marker = path / "level" if path.is_dir() else path.parent / "level"
    if marker.is_file():
        text = read_text(marker).strip()
        m = re.search(r"[1-5]", text)
        if m:
            return f"L{m.group(0)}"
    return ""


def parse_proto(text: str) -> dict:
    scalars: dict[str, str] = {}
    sections: dict[str, list[dict]] = {"inputs": [], "outputs": [], "attrs": []}
    section = None
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line and not line[0].isspace() and not line.startswith("-"):
            key, sep, rest = line.partition(":")
            key, rest = key.strip(), rest.strip()
            if sep and key in sections:
                section = None if rest.startswith("[") else key
                i += 1
                continue
            if sep and key in {"name", "category", "description", "formula", "schema",
                               "shape_support", "difficulty", "note"}:
                section = None
                parts = [rest]
                j = i + 1
                while j < len(lines):
                    nxt = lines[j]
                    if nxt and not nxt[0].isspace():
                        break
                    if nxt.strip():
                        parts.append(nxt.strip())
                    j += 1
                value = " ".join(p for p in parts if p).strip().strip("'\"")
                scalars[key] = value
                i = j
                continue
            if sep:
                section = None
        if section:
            s = line.strip()
            if line.startswith("- "):
                body = line[2:].strip()
                item = {"raw": [body]}
                m = re.match(r"name:\s*(.+)$", body)
                if m:
                    item["name"] = m.group(1).strip().strip("'\"")
                sections[section].append(item)
            elif s and sections[section]:
                cur = sections[section][-1]
                cur.setdefault("raw", []).append(s)
                m = re.match(r"name:\s*(.+)$", s)
                if m and "name" not in cur:
                    cur["name"] = m.group(1).strip().strip("'\"")
        i += 1
    return {
        "scalars": scalars,
        "inputs": sections["inputs"],
        "outputs": sections["outputs"],
        "attrs": sections["attrs"],
        "dtypes": sorted(set(DTYPE_RE.findall(text))),
    }


def split_dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = split_dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    if isinstance(node, ast.Call):
        return split_dotted(node.func) + "()"
    if isinstance(node, ast.Subscript):
        return split_dotted(node.value)
    return ""


def classify_call(name: str) -> str | None:
    last = name.lower().split(".")[-1]
    last = last.removesuffix("()")
    low = name.lower()
    if "attention" in low or "flash_attn" in low or "flash_attention" in low or "gqa" in low or "mla" in low:
        return "attention"
    if "quant" in low or "dequant" in low or "mxscale" in low:
        return "quant"
    if last in FFT:
        return "fft"
    if last in SPATIAL:
        return "spatial"
    if last in CONTRACTION:
        return "contraction"
    if last in INDEXING:
        return "indexing"
    if last in REDUCTION:
        return "reduction"
    if last in ELEMENTWISE:
        return "elementwise"
    return None


def analyze_reference(text: str) -> dict:
    counts = {
        "functions": 0, "classes": 0, "loops": 0, "conditionals": 0, "comprehensions": 0,
        "calls": 0, "matmul_operators": 0,
    }
    loop_nesting_max = 0
    features: dict[str, dict] = {}
    parse_error = ""
    arg_names: list[str] = []

    def add(bucket: str, example: str, line: int):
        slot = features.setdefault(bucket, {"count": 0, "examples": []})
        slot["count"] += 1
        if len(slot["examples"]) < 8:
            slot["examples"].append({"name": example, "line": line})
        else:
            slot["examples"].append("...")

    if not text:
        return {"counts": counts, "loop_nesting_max": 0, "features": features,
                "parse_error": "", "arg_names": []}

    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        parse_error = f"{exc.msg} at line {exc.lineno}"
        for bucket, pattern in DESC_PATTERNS.items():
            for m in re.finditer(pattern, text, re.I):
                line = text[:m.start()].count("\n") + 1
                add(f"regex:{bucket}", m.group(0), line)
        return {"counts": counts, "loop_nesting_max": 0, "features": features,
                "parse_error": parse_error, "arg_names": []}

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            if not arg_names:
                arg_names = [a.arg for a in node.args.args]

    def walk(node: ast.AST, loop_depth: int):
        nonlocal loop_nesting_max
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            counts["functions"] += 1
            walk(node.args, loop_depth)
            for stmt in node.body:
                walk(stmt, loop_depth)
            return
        if isinstance(node, ast.ClassDef):
            counts["classes"] += 1
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            counts["loops"] += 1
            loop_depth += 1
            loop_nesting_max = max(loop_nesting_max, loop_depth)
        if isinstance(node, ast.If):
            counts["conditionals"] += 1
        if isinstance(node, ast.IfExp):
            counts["conditionals"] += 1
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            counts["comprehensions"] += 1
        if isinstance(node, (ast.BinOp, ast.AugAssign)) and isinstance(getattr(node, "op", None), ast.MatMult):
            counts["matmul_operators"] += 1
            add("contraction", "@", getattr(node, "lineno", 0))
        if isinstance(node, ast.Call):
            counts["calls"] += 1
            name = split_dotted(node.func)
            bucket = classify_call(name)
            if bucket:
                add(bucket, name, node.lineno)
            last = name.lower().split(".")[-1]
            if last in {"item", "tolist"}:
                add("host_sync_or_branch", name, node.lineno)
            if last in {"any", "all", "nonzero"}:
                add("data_dependent_check", name, node.lineno)
            if last in {"cpy", "npu", "npu_format_cast"}:
                add("npu_specific", name, node.lineno)
        for child in ast.iter_child_nodes(node):
            walk(child, loop_depth)

    walk(tree, 0)

    keyword_lines: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        if STATE_KEYWORDS.search(line):
            keyword_lines.append({"line": lineno, "text": line.strip()[:160]})
            if len(keyword_lines) >= 12:
                break
    if keyword_lines:
        features["state_keywords"] = {"count": len(keyword_lines), "examples": keyword_lines}

    return {"counts": counts, "loop_nesting_max": loop_nesting_max,
            "features": features, "parse_error": parse_error, "arg_names": arg_names}


def analyze_desc(text: str) -> dict:
    lines = text.splitlines()
    phrase_lines: list[dict] = []
    for lineno, line in enumerate(lines, 1):
        if re.search(r"难度等级|为何是|定级|难度[:：]", line, re.I):
            phrase_lines.append({"line": lineno, "text": line.strip()[:200]})

    hits: dict[str, list[dict]] = {}
    for bucket, pattern in DESC_PATTERNS.items():
        bucket_hits = []
        for lineno, line in enumerate(lines, 1):
            if re.search(pattern, line, re.I):
                bucket_hits.append({"line": lineno, "text": line.strip()[:200]})
                if len(bucket_hits) >= 6:
                    break
        if bucket_hits:
            hits[bucket] = bucket_hits

    step_lines = [i for i, line in enumerate(lines, 1) if re.match(r"^\s*\d+\.\s+", line)]
    boundary_snippet = ""
    for i, line in enumerate(lines):
        if "本次评测边界" in line or "评测边界" in line:
            boundary_snippet = " ".join(l.strip() for l in lines[i:i + 8] if l.strip())[:500]
            break

    return {
        "lines": len(lines),
        "declared_phrases": phrase_lines,
        "feature_hits": hits,
        "numbered_step_lines": len(step_lines),
        "evaluation_boundary": boundary_snippet,
    }


def analyze_cases(text: str) -> dict:
    if not text:
        return {}
    common = {"case_id", "dtype", "input_shape", "note", "operator", "value_range",
              "attrs", "cases", "init_inputs", "inputs", "name", "shape", "type"}
    attr_keys: list[str] = []
    in_attrs = False
    for line in text.splitlines():
        stripped = line.strip()
        if re.match(r"^attrs:\s*$", stripped):
            in_attrs = True
            continue
        if in_attrs:
            if stripped and not line.startswith("  ") and not line.startswith("- "):
                in_attrs = False
                continue
            m = re.match(r"^\s+([A-Za-z_]\w*):", line)
            if m and m.group(1) not in common and m.group(1) not in attr_keys:
                attr_keys.append(m.group(1))
            if stripped.startswith("- ") and ":" not in stripped:
                in_attrs = False
    return {
        "case_count": len(re.findall(r"\bcase_id\s*:", text)),
        "dtypes": sorted(set(DTYPE_RE.findall(text))),
        "attr_keys": attr_keys[:30],
    }


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="operator directory (or a reference .py file)")
    parser.add_argument("--pretty", action="store_true", help="indent JSON output")
    args = parser.parse_args()

    target = Path(args.path).expanduser()
    if target.is_file():
        op_dir = target.parent
        model_path = target
    else:
        op_dir = target
        model_path = None

    proto_path = op_dir / "proto.yaml"
    desc_path = op_dir / "desc.md"
    if model_path is None:
        for name in ("model.py", "golden.py", "bench.py"):
            candidate = op_dir / name
            if candidate.is_file():
                model_path = candidate
                break
    cases_path = op_dir / "cases.yaml"
    if not cases_path.is_file():
        for name in ("prepared_cases.json", "model.json"):
            candidate = op_dir / name
            if candidate.is_file():
                cases_path = candidate
                break

    proto_text = read_text(proto_path)
    desc_text = read_text(desc_path)
    model_text = read_text(model_path)
    cases_text = read_text(cases_path)

    proto = parse_proto(proto_text)
    desc = analyze_desc(desc_text)
    reference = analyze_reference(model_text)
    cases = analyze_cases(cases_text)

    declared_difficulty = proto["scalars"].get("difficulty", "")
    directory_level = find_level_in_path(op_dir)

    desc_levels = set()
    for phrase in desc["declared_phrases"]:
        text = phrase["text"]
        m = re.search(
            r"(?:难度等级\s*[：:]?\s*|为何是\s*(?:约\s*)?|定级\s*(?:level\s*)?)"
            r"(?:L|level\s*)([1-5])", text, re.I)
        if m:
            desc_levels.add(f"L{m.group(1)}")
            continue
        if re.search(r"难度等级|为何是|定级", text, re.I):
            for m2 in re.finditer(r"(?:^|[^A-Za-z0-9])(?:L|level\s*)([1-5])\b", text, re.I):
                desc_levels.add(f"L{m2.group(1)}")

    conflicts = []
    if declared_difficulty and directory_level and declared_difficulty.upper() != directory_level:
        conflicts.append(
            f"proto difficulty={declared_difficulty} != directory level={directory_level}"
        )
    label = (declared_difficulty or directory_level).upper()
    if label and desc_levels:
        # "为何是 Lx" or similar prose disagreeing with the label is a known data smell.
        suspected = {lv for lv in desc_levels if lv != label}
        if suspected:
            conflicts.append(
                f"desc mentions {sorted(desc_levels)} while authoritative label is {label}"
            )

    hits = {k: v for k, v in desc["feature_hits"].items()}
    ref_features = reference["features"]
    truthy = lambda bucket: bool(hits.get(bucket)) or ref_features.get(bucket, {}).get("count", 0) > 0

    hints: list[str] = []
    if truthy("data_control"):
        hints.append("L5 candidate: data-driven control flow / instruction interpreter signal present")
    if truthy("matrix_state"):
        hints.append("L5 candidate: matrix-valued state updated across steps/chunks signal present")
    if hits.get("persistent_perf") or ref_features.get("persistent_perf"):
        hints.append("L5/perf-wall candidate: 'correct != fast' / persistent kernel prose present")
    if truthy("sparse") and truthy("backward"):
        hints.append("L5 candidate: sparse indexer backward + gradient fusion signal present")
    if truthy("attention") and truthy("contraction"):
        hints.append("L4 candidate: attention over matmul")
    if truthy("recurrence"):
        hints.append("L4 candidate: sequence recurrence / time-step dependency")
    if truthy("softmax_online"):
        hints.append("L4 candidate: online softmax / non-materialized large logits")
    if truthy("quant") and re.search(r"\bmx_?scale\b|\bmicroscaling\b|\bfp4\b|\bfp8\b|\be8m0\b|舍入模式|blocksize.*(?:scale|量化|分组)", desc_text, re.I):
        hints.append("L4 candidate: complex MX/FP4 quantization format")
    if truthy("fft"):
        hints.append("L4 candidate: non-native FFT/spectral algorithm")
    if ref_features.get("contraction", {}).get("count", 0) > 0 or hits.get("conv"):
        hints.append("L3 candidate: contraction / convolution / pooling")
    if ref_features.get("spatial", {}).get("count", 0) > 0 or hits.get("spatial"):
        hints.append("L3 candidate: spatial sampling / pooling")
    if truthy("sorting_select"):
        hints.append("L3 candidate: sort / select / unique / variable-length output")
    if hits.get("hash_state"):
        hints.append("L3 candidate: hash-table / slot state semantics")
    if hits.get("fusion") and desc["numbered_step_lines"] >= 3:
        hints.append("L3 candidate: multi-step fusion (>=3 numbered steps)")
    if truthy("reduction") or truthy("index"):
        hints.append("L2 candidate: single-axis reduction or indexing")
    if truthy("elementwise") and not (truthy("reduction") or truthy("index") or
                                      ref_features.get("contraction")):
        hints.append("L1 candidate: pointwise elementwise only")

    result = {
        "analysis_version": 1,
        "operator": op_dir.name,
        "paths": {
            "proto": str(proto_path) if proto_path.is_file() else None,
            "desc": str(desc_path) if desc_path.is_file() else None,
            "reference": str(model_path) if model_path and model_path.is_file() else None,
            "cases": str(cases_path) if cases_path.is_file() else None,
        },
        "declared": {
            "proto_difficulty": declared_difficulty or None,
            "directory_level": directory_level or None,
            "authoritative_label": label or None,
            "category": proto["scalars"].get("category") or None,
            "name": proto["scalars"].get("name") or None,
            "schema": proto["scalars"].get("schema") or None,
            "description": proto["scalars"].get("description") or None,
            "inputs": [i.get("name") for i in proto["inputs"] if i.get("name")],
            "input_count": len(proto["inputs"]),
            "outputs": [i.get("name") for i in proto["outputs"] if i.get("name")],
            "output_count": len(proto["outputs"]),
            "attrs": [i.get("name") for i in proto["attrs"] if i.get("name")],
            "attr_count": len(proto["attrs"]),
            "dtypes": proto["dtypes"],
        },
        "signals": {
            "desc": desc,
            "reference": reference,
            "cases": cases,
        },
        "label_conflict": conflicts or None,
        "heuristic_hints": hints,
        "notice": "Signals and hints are evidence only; assign L1-L5 with SKILL.md's rubric and anchors.",
    }
    print(json.dumps(result, ensure_ascii=False, indent=2 if args.pretty else None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
