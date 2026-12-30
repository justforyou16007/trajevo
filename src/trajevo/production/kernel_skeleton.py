"""Pre-staged universal AscendC kernel project skeleton generator.

Instantiates a ready-to-compile flat AscendC extension skeleton inside `<environment>/<op_name>/`
at task-packaging time (`kernel.py:package()`), so the solver agent can focus directly on operator
design, kernel math, tiling, and performance instead of exploring CANN directories or rewriting
CMake/setup/loader boilerplate.

Generality guarantees across all AscendC operator families (Vector, Cube/MatMul, CV/FlashAttention,
Quant/CATLASS, Reduce, Scatter/Gather, Multi-input/Multi-output, Optional args, Pure-scalar):

1. CMakeLists.txt:
   - Defaults to `Release` (`if(NOT CMAKE_BUILD_TYPE)`) without `FORCE`, so `-DCMAKE_BUILD_TYPE=...`
     works properly and profiling/speedup gates always run optimized builds.
   - Auto-discovers all `op_kernel/*.cpp` and `op_host/*.cpp` via `file(GLOB ...)` so adding
     dtype-specialized or split kernel/host translation units works without editing CMake.
   - Auto-includes `catlass/include` and `tl_templates` when vendored in the project, and exposes
     `${CMAKE_CURRENT_BINARY_DIR}/include` so both `#include "aclrtlaunch_<fn>.h"` and
     `#include "kernels/aclrtlaunch_<fn>.h"` resolve cleanly.
   - Links `tiling_api` / `platform` / `register` / `ascendcl` when present in `$ASCEND_HOME_PATH`
     (in addition to `kernels`, `torch_npu`, `m`, `dl`), so Matmul high-level `matmul_tiling` APIs,
     `PlatformAscendC`, and raw ACL calls link out of the box.
2. Identifier sanitization:
   - Benchmark task directory names often begin with digits (e.g. `10_Relu`, `3_LogicalNot`).
   - Python module names (`import ...`), C++ namespaces/identifiers, and `TORCH_LIBRARY` op names
     cannot start with a digit. We derive a valid C++/Python symbol `sym = op_symbol(op_name)`
     (e.g. `10_Relu` -> `op_10_Relu`), while keeping the folder name `<op_name>/` unchanged.
3. Dynamic signature extraction (adapted from `ProRL-Agent-Server/operator_runtime_t2a`):
   - Parses `model.py` (`Model.__init__`, `Model.forward`, `get_init_inputs`) and public case JSON
     to mirror parameter counts, types, optionality, defaults, and multi-tensor return arity across
     `model_new_ascendc.py`, `register.cpp`, `ops.h`, `op_host/<sym>.cpp`, and
     `op_kernel/<sym>_kernel.cpp`.
   - Falls back cleanly when `*args/**kwargs` or unparseable expressions appear, never rejecting an
     operator.
"""
from __future__ import annotations

import ast
import json
import keyword
import operator
import re
from dataclasses import dataclass, field
from pathlib import Path

_UNKNOWN = object()
_TENSOR_VAL = object()

_BINOPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.FloorDiv: operator.floordiv,
    ast.Div: operator.truediv,
}


@dataclass
class _Param:
    name: str
    kind: str  # tensor|tensor?|int|int?|float|float?|bool|str|int[]|int[]?|tensor[]|unknown
    default: str | None = None
    in_op: bool = True


@dataclass
class _OpSig:
    fwd: list[_Param] = field(default_factory=list)
    kwonly: list[_Param] = field(default_factory=list)
    init: list[_Param] = field(default_factory=list)
    ret_arity: int = 1
    init_storage: str = "named"  # named | args_kwargs
    fwd_vararg: bool = False
    notes: list[str] = field(default_factory=list)


_SCHEMA_TYPE = {
    "tensor": "Tensor",
    "tensor?": "Tensor?",
    "int": "int",
    "int?": "int?",
    "float": "float",
    "float?": "float?",
    "bool": "bool",
    "str": "str",
    "int[]": "int[]",
    "int[]?": "int[]?",
    "tensor[]": "Tensor[]",
}

_CPP_TYPE = {
    "tensor": "const at::Tensor &",
    "tensor?": "const c10::optional<at::Tensor> &",
    "int": "int64_t ",
    "int?": "const c10::optional<int64_t> &",
    "float": "double ",
    "float?": "const c10::optional<double> &",
    "bool": "bool ",
    "str": "const std::string &",
    "int[]": "at::IntArrayRef ",
    "int[]?": "at::OptionalIntArrayRef ",
    "tensor[]": "at::TensorList ",
}

_KERNEL_SCALAR = {"int": "int64_t", "float": "float", "bool": "int64_t"}

_CPP_RESERVED = frozenset({
    "alignas", "alignof", "and", "and_eq", "asm", "auto", "bitand", "bitor", "bool", "break",
    "case", "catch", "char", "class", "compl", "const", "constexpr", "continue", "default",
    "delete", "do", "double", "else", "enum", "explicit", "export", "extern", "false", "float",
    "for", "friend", "goto", "if", "inline", "int", "long", "mutable", "namespace", "new",
    "noexcept", "not", "not_eq", "nullptr", "operator", "or", "or_eq", "private", "protected",
    "public", "register", "return", "short", "signed", "sizeof", "static", "struct", "switch",
    "template", "this", "throw", "true", "try", "typedef", "typeid", "typename", "union",
    "unsigned", "using", "virtual", "void", "volatile", "while", "xor", "xor_eq",
})


def op_symbol(op_name: str) -> str:
    """Convert an operator directory name (e.g. `10_Relu`) to a valid Python/C++ identifier."""
    cleaned = re.sub(r"[^0-9A-Za-z_]+", "_", op_name).strip("_")
    if not cleaned:
        cleaned = "custom_op"
    if cleaned[0].isdigit() or keyword.iskeyword(cleaned) or cleaned in _CPP_RESERVED:
        cleaned = f"op_{cleaned}"
    return cleaned


def _safe_cpp_param(name: str) -> str:
    """Ensure a parameter name from Python does not collide with C++ keywords."""
    if name in _CPP_RESERVED or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        return f"arg_{name}"
    return name


def _camel(name: str) -> str:
    """Convert a symbol into a valid C++ CamelCase class suffix (`Kernel<OpName>`)."""
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", name) if p]
    joined = "".join(p[:1].upper() + p[1:] for p in parts)
    if not joined or joined[0].isdigit():
        return f"Op{joined}"
    return joined


def _module_consts(tree: ast.AST) -> dict:
    raw = {}
    for node in getattr(tree, "body", []):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            raw[node.targets[0].id] = node.value
    consts: dict = {}

    def _resolve(node, depth: int = 0):
        if depth > 8:
            return _UNKNOWN
        try:
            return ast.literal_eval(node)
        except Exception:
            pass
        if isinstance(node, ast.Name) and node.id in raw:
            return _resolve(raw[node.id], depth + 1)
        if isinstance(node, (ast.Tuple, ast.List)):
            vals = [_resolve(e, depth + 1) for e in node.elts]
            if any(v is _UNKNOWN for v in vals):
                return _UNKNOWN
            return tuple(vals) if isinstance(node, ast.Tuple) else vals
        if isinstance(node, ast.BinOp) and type(node.op) in _BINOPS:
            l_val = _resolve(node.left, depth + 1)
            r_val = _resolve(node.right, depth + 1)
            if l_val is not _UNKNOWN and r_val is not _UNKNOWN:
                try:
                    return _BINOPS[type(node.op)](l_val, r_val)
                except Exception:
                    return _UNKNOWN
        return _UNKNOWN

    for name, node in raw.items():
        val = _resolve(node)
        if val is not _UNKNOWN:
            consts[name] = val
    return consts


def _eval_const(node, consts: dict):
    try:
        return ast.literal_eval(node)
    except Exception:
        pass
    if isinstance(node, ast.Name) and node.id in consts:
        return consts[node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        vals = [_eval_const(e, consts) for e in node.elts]
        if any(v is _UNKNOWN for v in vals):
            return _UNKNOWN
        return tuple(vals) if isinstance(node, ast.Tuple) else vals
    return _UNKNOWN


def _value_kind(v) -> str:
    if v is _TENSOR_VAL:
        return "tensor"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str"
    if isinstance(v, (list, tuple)) and all(isinstance(x, int) and not isinstance(x, bool) for x in v):
        return "int[]"
    return "unknown"


def _ann_kind(node) -> str | None:
    if node is None:
        return None
    try:
        text = ast.unparse(node).replace(" ", "")
    except Exception:
        return None
    if text in ("torch.Tensor", "Tensor"):
        return "tensor"
    if text in ("Optional[torch.Tensor]", "Optional[Tensor]", "torch.Tensor|None", "Tensor|None"):
        return "tensor?"
    if text in ("int", "float", "bool", "str"):
        return text
    # A container keeps its element kind: `List[torch.Tensor]` is a list of tensors, not an int
    # list. Treating every container as `int[]` declared the wrong schema (and the host then built
    # a scalar-driven placeholder that launches no kernel at all), so such an operator produced a
    # shared object with nothing in it and failed to link.
    for wrapper in ("List", "list", "Sequence", "sequence", "Tuple", "tuple"):
        for name in (wrapper, "typing." + wrapper):
            prefix = f"{name}["
            if text.startswith(prefix) and text.endswith("]"):
                inner = _ann_kind(ast.parse(text[len(prefix):-1], mode="eval").body)
                if inner in ("tensor", "tensor?"):
                    return "tensor[]"
                if inner in ("int", "float", "bool", "str"):
                    return "int[]"
                return "int[]"
    if text in ("list", "List", "sequence", "Sequence", "tuple", "Tuple"):
        return "int[]"
    return None


def _json_param_kinds(json_path: Path | None) -> dict[str, str]:
    """Infer parameter kinds from the first row of the operator's public case JSONL."""
    kinds: dict[str, str] = {}
    if not json_path or not json_path.is_file():
        return kinds
    try:
        case = None
        with open(json_path, encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    case = json.loads(line)
                    break
        if not isinstance(case, dict):
            return kinds
    except Exception:
        return kinds
    for ent in case.get("inputs", []):
        if not isinstance(ent, dict):
            continue
        name, typ = ent.get("name"), ent.get("type")
        if not name:
            continue
        if typ == "tensor":
            kinds[name] = "tensor?" if ent.get("required") is False else "tensor"
        elif typ == "tensor_list":
            kinds[name] = "tensor[]"
        elif typ in ("int", "float", "bool", "str"):
            kinds[name] = typ
        elif typ == "scalar":
            kinds[name] = "float"
        elif typ == "attr":
            val = ent.get("value")
            kind = _value_kind(val) if val is not None else "unknown"
            kinds[name] = kind if kind != "unknown" else "int"
    return kinds


def _get_init_values(tree: ast.AST, consts: dict) -> list:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "get_init_inputs":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and isinstance(sub.value, (ast.List, ast.Tuple)):
                    vals = []
                    for elt in sub.value.elts:
                        val = _eval_const(elt, consts)
                        if val is _UNKNOWN and isinstance(elt, ast.Call):
                            try:
                                if "tensor" in ast.unparse(elt.func):
                                    val = _TENSOR_VAL
                            except Exception:
                                pass
                        vals.append(val)
                    return vals
    return []


def _opt_wrap(kind: str) -> str:
    return {
        "tensor": "tensor?",
        "int": "int?",
        "float": "float?",
        "int[]": "int[]?",
    }.get(kind, kind)


def _extract_op_signature(task_path: Path, json_path: Path | None) -> _OpSig | None:
    """Statically inspect `model.py` (`Model.__init__` / `forward`) and optional public JSON."""
    try:
        tree = ast.parse(task_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    model = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Model":
            model = node
            break
    if model is None:
        return None
    init_fn = fwd_fn = None
    for item in model.body:
        if isinstance(item, ast.FunctionDef) and item.name == "__init__":
            init_fn = item
        elif isinstance(item, ast.FunctionDef) and item.name == "forward":
            fwd_fn = item
    if fwd_fn is None:
        return None

    consts = _module_consts(tree)
    json_kinds = _json_param_kinds(json_path)
    notes: list[str] = []

    def _fwd_kind(arg: ast.arg, dflt) -> str:
        kind = json_kinds.get(arg.arg) or _ann_kind(arg.annotation)
        if kind is None and dflt is not None:
            dv = _eval_const(dflt, consts)
            if dv is not _UNKNOWN:
                k2 = _value_kind(dv)
                if k2 != "unknown":
                    kind = k2
        if kind is None:
            kind = "tensor"
        if isinstance(dflt, ast.Constant) and dflt.value is None:
            kind = _opt_wrap(kind)
        return kind

    fwd: list[_Param] = []
    kwonly: list[_Param] = []
    fwd_vararg = False
    args_node = fwd_fn.args
    pos = args_node.args[1:]
    if args_node.vararg or args_node.kwarg:
        fwd_vararg = True
        notes.append("forward 含 *args/**kwargs，op 调用按单输入兜底，请按算子语义自行接线")
    bad_names = any(not x.arg.isidentifier() or keyword.iskeyword(x.arg) for x in pos)
    if bad_names:
        fwd_vararg = True
        notes.append("forward 参数名不可静态镜像，按单输入兜底")
    if not fwd_vararg:
        defaults = [None] * (len(pos) - len(args_node.defaults)) + list(args_node.defaults)
        for arg, dflt in zip(pos, defaults):
            fwd.append(
                _Param(
                    arg.arg,
                    _fwd_kind(arg, dflt),
                    ast.unparse(dflt) if dflt is not None else None,
                )
            )
        for arg, dflt in zip(args_node.kwonlyargs, args_node.kw_defaults):
            kind = _fwd_kind(arg, dflt)
            kwonly.append(
                _Param(arg.arg, kind, ast.unparse(dflt) if dflt is not None else "None")
            )
    else:
        fwd = [_Param("x", "tensor")]

    ret_arity = 1
    for sub in ast.walk(fwd_fn):
        if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Tuple):
            ret_arity = max(ret_arity, len(sub.value.elts))

    init: list[_Param] = []
    init_storage = "named"
    if init_fn is not None and (init_fn.args.vararg or init_fn.args.kwarg):
        init_storage = "args_kwargs"
        notes.append(
            "Model.__init__ 含 *args/**kwargs，ModelNew 用 *args/**kwargs 收纳；"
            "若 kernel 需要标量参数请自行接线并同步 register.cpp/ops.h/op_host"
        )
    init_values = _get_init_values(tree, consts)
    if init_fn is not None and init_storage == "named":
        ipos = init_fn.args.args[1:]
        if any(not x.arg.isidentifier() or keyword.iskeyword(x.arg) for x in ipos):
            init_storage = "args_kwargs"
            notes.append("Model.__init__ 参数名不可静态镜像，用 *args/**kwargs 收纳")
        else:
            idefaults = [None] * (len(ipos) - len(init_fn.args.defaults)) + list(init_fn.args.defaults)
            seen_names = {p.name for p in fwd} | {p.name for p in kwonly}
            for idx, (arg, dflt) in enumerate(zip(ipos, idefaults)):
                val = init_values[idx] if idx < len(init_values) else _UNKNOWN
                kind = _value_kind(val) if val is not _UNKNOWN else "unknown"
                if kind == "unknown" and dflt is not None:
                    dv = _eval_const(dflt, consts)
                    if dv is not _UNKNOWN:
                        kind = _value_kind(dv)
                if kind == "unknown":
                    ann = _ann_kind(arg.annotation)
                    if ann is not None:
                        kind = ann
                in_op = kind != "unknown" and arg.arg not in seen_names
                if in_op and isinstance(dflt, ast.Constant) and dflt.value is None:
                    kind = _opt_wrap(kind)
                if not in_op:
                    notes.append(
                        f"init 参数 {arg.arg} 未自动纳入 op 签名；若 kernel 需要请自行接线并同步"
                    )
                init.append(
                    _Param(
                        arg.arg,
                        kind,
                        ast.unparse(dflt) if dflt is not None else None,
                        in_op=in_op,
                    )
                )

    return _OpSig(
        fwd=fwd,
        kwonly=kwonly,
        init=init,
        ret_arity=ret_arity,
        init_storage=init_storage,
        fwd_vararg=fwd_vararg,
        notes=notes,
    )


def _schema_default(param: _Param) -> str | None:
    if param.default is None:
        return None
    default = param.default
    if param.kind == "bool":
        return default
    if param.kind == "str":
        return json.dumps(default.strip("'\""))
    if default == "None":
        return "None"
    if param.kind.endswith("[]"):
        try:
            vals = ast.literal_eval(default)
        except (ValueError, SyntaxError):
            vals = None
        if isinstance(vals, (tuple, list)):
            return "[" + ", ".join(str(v) for v in vals) + "]"
    return default


def _ordered_params(sig: _OpSig) -> tuple[list[_Param], str, str]:
    ordered = (
        [p for p in sig.fwd if p.in_op]
        + [p for p in sig.init if p.in_op]
        + [p for p in sig.kwonly if p.in_op]
    )
    seen_default = False
    keep_defaults = True
    for param in ordered:
        if seen_default and param.default is None:
            keep_defaults = False
            break
        if param.default is not None:
            seen_default = True
    schema_args: list[str] = []
    cpp_args: list[str] = []
    for param in ordered:
        default = _schema_default(param) if keep_defaults else None
        schema_args.append(f"{_SCHEMA_TYPE[param.kind]} {param.name}" + (f"={default}" if default else ""))
        cpp_args.append(f"{_CPP_TYPE[param.kind]}{_safe_cpp_param(param.name)}")
    return ordered, ", ".join(schema_args), ", ".join(cpp_args)


def _ret_cpp(sig: _OpSig) -> str:
    if sig.ret_arity <= 1:
        return "at::Tensor"
    return "std::tuple<" + ", ".join(["at::Tensor"] * sig.ret_arity) + ">"


def _render_cmakelists(sym: str) -> str:
    return f"""cmake_minimum_required(VERSION 3.16.0)
project({sym}_kernel)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

set(SOC_VERSION "$ENV{{SOC_VERSION}}" CACHE STRING "system on chip type")
set(ASCEND_CANN_PACKAGE_PATH "$ENV{{ASCEND_HOME_PATH}}" CACHE PATH "ASCEND CANN package installation directory")
set(RUN_MODE "npu" CACHE STRING "run mode: npu")
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE "Release" CACHE STRING "Build type Release/Debug (default Release)")
endif()
set(CMAKE_LIBRARY_OUTPUT_DIRECTORY "${{CMAKE_CURRENT_BINARY_DIR}}")

if(EXISTS ${{ASCEND_CANN_PACKAGE_PATH}}/tools/tikcpp/ascendc_kernel_cmake)
    set(ASCENDC_CMAKE_DIR ${{ASCEND_CANN_PACKAGE_PATH}}/tools/tikcpp/ascendc_kernel_cmake)
elseif(EXISTS ${{ASCEND_CANN_PACKAGE_PATH}}/compiler/tikcpp/ascendc_kernel_cmake)
    set(ASCENDC_CMAKE_DIR ${{ASCEND_CANN_PACKAGE_PATH}}/compiler/tikcpp/ascendc_kernel_cmake)
elseif(EXISTS ${{ASCEND_CANN_PACKAGE_PATH}}/ascendc_devkit/tikcpp/samples/cmake)
    set(ASCENDC_CMAKE_DIR ${{ASCEND_CANN_PACKAGE_PATH}}/ascendc_devkit/tikcpp/samples/cmake)
else()
    message(FATAL_ERROR "ascendc_kernel_cmake does not exist, please check whether the cann package is installed.")
endif()
include(${{ASCENDC_CMAKE_DIR}}/ascendc.cmake)

# 自动发现 op_kernel/ 与 op_host/ 下的全部 .cpp（支持按 dtype/阶段拆多文件）
file(GLOB KERNEL_SRCS CONFIGURE_DEPENDS "${{CMAKE_CURRENT_SOURCE_DIR}}/op_kernel/*.cpp")
file(GLOB HOST_SRCS CONFIGURE_DEPENDS "${{CMAKE_CURRENT_SOURCE_DIR}}/op_host/*.cpp")

# Device kernel -> 静态库
ascendc_library(kernels STATIC
    ${{KERNEL_SRCS}}
)

set(_KERNEL_EXTRA_INCLUDES "")
if(EXISTS "${{CMAKE_CURRENT_SOURCE_DIR}}/catlass/include")
    list(APPEND _KERNEL_EXTRA_INCLUDES "${{CMAKE_CURRENT_SOURCE_DIR}}/catlass/include")
endif()
if(EXISTS "${{CMAKE_CURRENT_SOURCE_DIR}}/../catlass/include")
    list(APPEND _KERNEL_EXTRA_INCLUDES "${{CMAKE_CURRENT_SOURCE_DIR}}/../catlass/include")
endif()
if(EXISTS "${{CMAKE_CURRENT_SOURCE_DIR}}/tl_templates")
    list(APPEND _KERNEL_EXTRA_INCLUDES "${{CMAKE_CURRENT_SOURCE_DIR}}/tl_templates")
endif()

ascendc_include_directories(kernels PRIVATE
    ${{CMAKE_CURRENT_SOURCE_DIR}}
    ${{CMAKE_CURRENT_SOURCE_DIR}}/op_kernel
    ${{CMAKE_CURRENT_SOURCE_DIR}}/utils
    ${{_KERNEL_EXTRA_INCLUDES}}
    ${{ASCEND_CANN_PACKAGE_PATH}}/include
    ${{ASCEND_CANN_PACKAGE_PATH}}/include/experiment/runtime
    ${{ASCEND_CANN_PACKAGE_PATH}}/include/experiment/msprof
)

# Host (op_host/*.cpp + register.cpp) -> {sym}_ext.so（扁平扩展名，供 load_library / wheel 共用）
add_library({sym}_ext SHARED
    ${{HOST_SRCS}}
    ${{CMAKE_CURRENT_SOURCE_DIR}}/register.cpp
)

set(_OPTIONAL_CANN_LIBS "")
foreach(_lib tiling_api platform register ascendcl)
    find_library(_FOUND_${{_lib}} NAMES ${{_lib}}
        HINTS
            "${{ASCEND_CANN_PACKAGE_PATH}}/lib64"
            "${{ASCEND_CANN_PACKAGE_PATH}}/runtime/lib64"
            "${{ASCEND_CANN_PACKAGE_PATH}}/opp/built-in/op_impl/ai_core/tbe/op_tiling/lib/linux/aarch64"
            "${{ASCEND_CANN_PACKAGE_PATH}}/opp/built-in/op_impl/ai_core/tbe/op_tiling/lib/linux/x86_64"
    )
    if(_FOUND_${{_lib}})
        list(APPEND _OPTIONAL_CANN_LIBS ${{_FOUND_${{_lib}}}})
    endif()
endforeach()

target_link_libraries({sym}_ext PRIVATE
    kernels
    torch_npu
    ${{_OPTIONAL_CANN_LIBS}}
    m
    dl
)

execute_process(COMMAND python3 -c "import os; import torch; print(os.path.dirname(torch.__file__))"
    OUTPUT_STRIP_TRAILING_WHITESPACE
    OUTPUT_VARIABLE TORCH_PATH
)
set(ENV{{ASCEND_HOME_PATH}} ${{ASCEND_CANN_PACKAGE_PATH}})
execute_process(COMMAND python3 -c "import os; import torch_npu; print(os.path.dirname(torch_npu.__file__))"
    OUTPUT_STRIP_TRAILING_WHITESPACE
    OUTPUT_VARIABLE TORCH_NPU_PATH
)

target_link_directories({sym}_ext PRIVATE
    ${{TORCH_PATH}}/lib
    ${{TORCH_NPU_PATH}}/lib
    ${{ASCEND_CANN_PACKAGE_PATH}}/lib64
)

target_include_directories({sym}_ext PRIVATE
    ${{CMAKE_CURRENT_SOURCE_DIR}}
    ${{CMAKE_CURRENT_SOURCE_DIR}}/op_kernel
    ${{CMAKE_CURRENT_SOURCE_DIR}}/utils
    ${{CMAKE_CURRENT_BINARY_DIR}}/include
    ${{_KERNEL_EXTRA_INCLUDES}}
    ${{TORCH_NPU_PATH}}/include
    ${{TORCH_PATH}}/include
    ${{TORCH_PATH}}/include/torch/csrc/api/include
    ${{ASCEND_CANN_PACKAGE_PATH}}/include
    ${{ASCEND_CANN_PACKAGE_PATH}}/include/experiment/platform
    ${{ASCEND_CANN_PACKAGE_PATH}}/include/experiment/runtime
)

execute_process(COMMAND python3 -m pybind11 --includes
    OUTPUT_STRIP_TRAILING_WHITESPACE
    OUTPUT_VARIABLE PYBIND11_INC
)
string(REPLACE " " ";" PYBIND11_INC ${{PYBIND11_INC}})
target_compile_options({sym}_ext PRIVATE
    ${{PYBIND11_INC}}
    -D_GLIBCXX_USE_CXX11_ABI=1
)

execute_process(COMMAND python3 -c "import sysconfig; print(sysconfig.get_config_var('EXT_SUFFIX') or '.so')"
    OUTPUT_STRIP_TRAILING_WHITESPACE
    OUTPUT_VARIABLE PYTHON_EXTENSION_SUFFIX
)
set_target_properties({sym}_ext PROPERTIES
    OUTPUT_NAME {sym}_ext
    PREFIX ""
    SUFFIX "${{PYTHON_EXTENSION_SUFFIX}}"
)
"""


def _render_setup_py(sym: str) -> str:
    return f'''"""自包含 setup.py（固定打包机制，默认原样保留）。

要点：
- 扩展名使用扁平名 "{sym}_ext"，与 CMakeLists.txt 的 OUTPUT_NAME 保持一致；
- `python3 setup.py bdist_wheel` 直接打包 `kernel/build/{sym}_ext*.so`（若尚未编译则自动触发 cmake + make）。
"""
import glob
import os
import subprocess
from pathlib import Path

import setuptools
from setuptools.command.build_ext import build_ext
from torch_npu.utils.cpp_extension import NpuExtension

OP_NAME = "{sym}"
EXT_NAME = f"{{OP_NAME}}_ext"
HERE = Path(__file__).resolve().parent
BUILD_DIR = HERE / "build"


class _BuildExt(build_ext):
    def run(self):
        so_files = glob.glob(str(BUILD_DIR / f"{{EXT_NAME}}*.so"))
        if not so_files:
            os.makedirs(BUILD_DIR, exist_ok=True)
            soc_ver = os.environ.get("SOC_VERSION", "Ascend910B2")
            ascend = os.environ.get("ASCEND_HOME_PATH", "")
            subprocess.check_call(
                [
                    "cmake",
                    str(HERE),
                    f"-DSOC_VERSION={{soc_ver}}",
                    f"-DASCEND_CANN_PACKAGE_PATH={{ascend}}",
                    "-DCMAKE_BUILD_TYPE=Release",
                ],
                cwd=BUILD_DIR,
            )
            subprocess.check_call(["make", f"-j{{os.cpu_count() or 4}}"], cwd=BUILD_DIR)
        self.build_lib = str(BUILD_DIR)
        super().run()


setuptools.setup(
    name=OP_NAME,
    version="0.1.0",
    description=f"{{OP_NAME}} AscendC kernel",
    ext_modules=[NpuExtension(EXT_NAME, sources=[])],
    cmdclass={{"build_ext": _BuildExt}},
    license="BSD 3-Clause",
    python_requires=">=3.8",
)
'''


def _render_torch_kernel_helper_h() -> str:
    return """/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * This program is free software; you can redistribute it and/or modify it under the terms and conditions of
 * CANN Open Software License Agreement Version 2.0 (the "License").
 */

#ifndef TORCH_KERNEL_HELPER_H
#define TORCH_KERNEL_HELPER_H

#include <tuple>
#include <ATen/ATen.h>
#include <torch/library.h>

#include "torch_npu/csrc/core/npu/NPUStream.h"
#include "torch_npu/csrc/framework/OpCommand.h"

namespace ascend_kernel {

#define DEVICE_TYPE c10::DeviceType::PrivateUse1

class TorchNpuHelper {
public:
    inline static at::Tensor CopyTensorHostToDevice(const at::Tensor &cpu_tensor)
    {
        at::Tensor cpuPinMemTensor = cpu_tensor.pin_memory();
        int deviceIndex = 0;
        c10_npu::GetDevice(&deviceIndex);
        return cpuPinMemTensor.to(c10::Device(DEVICE_TYPE, deviceIndex), cpuPinMemTensor.scalar_type(), true, true);
    }

    inline static at::Tensor CopyScalarToDevice(const c10::Scalar &cpu_scalar, at::ScalarType scalar_data_type)
    {
        return CopyTensorHostToDevice(scalar_to_tensor(cpu_scalar).to(scalar_data_type));
    }

    inline static void *ConvertType(const at::Tensor &at_tensor)
    {
        return const_cast<void *>(at_tensor.data_ptr());
    }

    template <typename T>
    inline static T ConvertType(T value)
    {
        return value;
    }

    template <typename... Ts>
    inline static constexpr auto ConvertTypes(Ts &...args)
    {
        return std::make_tuple(ConvertType(args)...);
    }
};

// 兼容别名：部分示例使用 TorchKernelHelper
using TorchKernelHelper = TorchNpuHelper;

}  // namespace ascend_kernel

/**
 * @brief Launch AscendC kernel on the current NPU stream.
 *
 * 注意：除 kernel_name/blockdim 外，所有可变实参必须是具名左值变量（禁止传临时表达式或字面量）。
 */
#define EXEC_KERNEL_CMD(kernel_name, blockdim, ...)                                       \\
    do {                                                                                  \\
        auto acl_stream = c10_npu::getCurrentNPUStream().stream(false);                   \\
        auto converted_params = ascend_kernel::TorchNpuHelper::ConvertTypes(__VA_ARGS__); \\
        auto acl_call = [acl_stream, blockdim, converted_params]() -> int {               \\
            std::apply(                                                                   \\
                [&](auto &&...params) {                                                   \\
                    ACLRT_LAUNCH_KERNEL(kernel_name)                                      \\
                    (blockdim, acl_stream, params...);                                    \\
                },                                                                        \\
                converted_params);                                                        \\
            return 0;                                                                     \\
        };                                                                                \\
        at_npu::native::OpCommand::RunOpApi(#kernel_name, acl_call);                      \\
    } while (false)

#endif  // TORCH_KERNEL_HELPER_H
"""


def _render_model_new(sym: str, sig: _OpSig) -> str:
    lines = [
        "import glob as _glob",
        "import importlib.util as _importlib_util",
        "from pathlib import Path",
        "",
        "import torch",
        "import torch.nn as nn",
        "",
        '_KERNEL_BUILD = Path(__file__).resolve().parent / "kernel" / "build"',
        f'_EXT_GLOB = "{sym}_ext*.so"',
        "",
        "# 双路径加载器（固定机制，请原样保留）：",
        "# register.cpp 使用 TORCH_LIBRARY 注册（无 PYBIND11_MODULE），必须经由 torch.ops.load_library 加载 .so。",
        "# 优先加载当前工程新编出的 kernel/build/，再回退到已安装的 wheel，避免命中环境里残留的旧 .so。",
        "def _load_ascendc_library() -> None:",
        "    libs = sorted(_glob.glob(str(_KERNEL_BUILD / _EXT_GLOB)))",
        "    if libs:",
        "        torch.ops.load_library(libs[0])",
        "        return",
        f'    spec = _importlib_util.find_spec("{sym}_ext")',
        "    if spec is not None and spec.origin:",
        "        torch.ops.load_library(spec.origin)",
        "        return",
        "    try:",
        f"        import {sym}_ext  # noqa: F401",
        "    except ImportError as exc:",
        f'        raise RuntimeError("未能找到已编译的 {sym}_ext 扩展库，请先编译 kernel/") from exc',
        "",
        "_load_ascendc_library()",
        "",
        "",
        "class ModelNew(nn.Module):",
        "    # 骨架按 model.py 静态镜像签名，不代表已实现算子语义；请按 model.py 补全子模块/状态与完整返回。",
        "    # 若算子接口确需调整，请同步更新 register.cpp / ops.h / op_host 与此处调用。",
    ]
    if sig.init_storage == "args_kwargs":
        lines += [
            "    def __init__(self, *args, **kwargs):",
            "        super().__init__()",
            "        self._init_args = args",
            "        self._init_kwargs = kwargs",
            "        # TODO: 请按 model.py 的 Model.__init__ 补全参数与子模块状态。",
        ]
    elif sig.init:
        parts = [f"{p.name}={p.default}" if p.default is not None else p.name for p in sig.init]
        lines.append(f"    def __init__(self, {', '.join(parts)}):")
        lines.append("        super().__init__()")
        for p in sig.init:
            lines.append(f"        self.{p.name} = {p.name}")
            if not p.in_op:
                lines.append(
                    f"        # TODO: init 参数 {p.name} 未自动进入 op 签名，如 kernel 需要请同步接线"
                )
    else:
        lines += ["    def __init__(self):", "        super().__init__()"]

    lines.append("")
    if sig.fwd_vararg:
        lines += [
            "    def forward(self, *args):",
            "        x = args[0]",
            "        # TODO: forward 含 *args/**kwargs，请按 model.py 补全完整入参与返回值。",
            f"        return torch.ops.npu.{sym}(x)",
        ]
        return "\n".join(lines) + "\n"

    parts = [f"{p.name}={p.default}" if p.default is not None else p.name for p in sig.fwd]
    if sig.kwonly:
        parts.append("*")
        for p in sig.kwonly:
            parts.append(f"{p.name}={p.default if p.default is not None else 'None'}")
    lines.append(f"    def forward(self, {', '.join(parts)}):")
    call_args = [p.name for p in sig.fwd if p.in_op]
    call_args += [f"self.{p.name}" for p in sig.init if p.in_op]
    call_args += [f"{p.name}={p.name}" for p in sig.kwonly if p.in_op]
    lines.append(f"        return torch.ops.npu.{sym}({', '.join(call_args)})")
    return "\n".join(lines) + "\n"


def _render_register_cpp(sym: str, sig: _OpSig, ordered: list[_Param], schema_args: str) -> str:
    ret = "Tensor" if sig.ret_arity <= 1 else "(" + ", ".join(["Tensor"] * sig.ret_arity) + ")"
    dispatch_key = (
        "PrivateUse1"
        if any(p.kind in ("tensor", "tensor[]") for p in ordered)
        else "CatchAll"
    )
    return f"""#include <torch/extension.h>
#include <torch/library.h>

#include "ops.h"

namespace {{

// 使用 TORCH_LIBRARY 注册到 torch.ops.npu.{sym}（不加 PYBIND11_MODULE）。
// 如需多入口（例如按 dtype 分派）或修改参数签名，请与 ops.h / op_host/{sym}.cpp / model_new_ascendc.py 同步。
TORCH_LIBRARY_FRAGMENT(npu, m)
{{
    m.def("{sym}({schema_args}) -> {ret}");
}}

TORCH_LIBRARY_IMPL(npu, {dispatch_key}, m)
{{
    m.impl("{sym}", TORCH_FN(ascend_kernel::{sym}));
}}

}}  // namespace
"""


def _render_ops_h(sym: str, sig: _OpSig, cpp_args: str) -> str:
    return f"""#ifndef OPS_H
#define OPS_H

#include <string>
#include <tuple>
#include <torch/extension.h>

namespace ascend_kernel {{

// Host 算子入口声明；与 register.cpp / op_host/{sym}.cpp 保持签名一致。
{_ret_cpp(sig)} {sym}({cpp_args});

}}  // namespace ascend_kernel

#endif  // OPS_H
"""


def _render_op_host_cpp(sym: str, sig: _OpSig, ordered: list[_Param], cpp_args: str) -> str:
    tensors = [p for p in ordered if p.kind == "tensor"]
    tensor_lists = [p for p in ordered if p.kind == "tensor[]"]
    # Must match `_render_op_kernel_cpp`: one input queue per tensor input (at least one) plus one
    # output queue, each with `BUFFER_NUM = 2` buffers.
    n_inputs = max(1, len(tensors))
    buffer_slots = (n_inputs + 1) * 2
    unwired = [
        p for p in ordered
        if p.kind in ("tensor?", "int?", "float?", "str", "int[]", "int[]?", "tensor[]")
    ]
    scalars = [p for p in ordered if p.kind in _KERNEL_SCALAR]

    lines: list[str] = [
        f"// {sym} op_host — 参数校验 + 动态 Tiling + EXEC_KERNEL_CMD 启动",
        "// 注意：下方为可编译的最小占位骨架，请按 model.py 语义改写校验、输出 shape/dtype、",
        "// Tiling（可改用自定义 Tiling struct / NPU tensor / workspace）与核数选择（AIV / AIC / MIX）。",
        "#include <algorithm>",
        "#include <cstdint>",
        "#include <tuple>",
        "",
        "#include <torch/extension.h>",
        "#include <torch/library.h>",
        "",
        '#include "torch_kernel_helper.h"',
        '#include "tiling/platform/platform_ascendc.h"',
        "",
        f"// 由 CMake 从 op_kernel/{sym}_kernel.cpp 的 __global__ 入口自动生成。",
        f'#include "aclrtlaunch_{sym}_kernel.h"',
        "",
        "namespace ascend_kernel {",
        "",
        "constexpr int64_t CACHE_LINE_BYTE_LENGTH = 512;",
        "",
        f"{_ret_cpp(sig)} {sym}({cpp_args})",
        "{",
    ]

    first = None
    if tensors:
        first = _safe_cpp_param(tensors[0].name)
    elif tensor_lists:
        p_name = _safe_cpp_param(tensor_lists[0].name)
        lines += [
            f"    // {p_name} 是 Tensor[]；占位仅取第 1 个张量，请按算子语义处理全部元素。",
            f'    TORCH_CHECK({p_name}.size() > 0, "{sym}: {p_name} must be non-empty");',
            f"    at::Tensor _x0 = {p_name}[0];",
        ]
        first = "_x0"

    if first is None:
        for p in unwired:
            lines.append(f"    // TODO: {p.name}({_SCHEMA_TYPE[p.kind]}) 请按算子语义接线")
        lines.append("    // TODO: 纯标量驱动算子，请按 model.py 分配 NPU 输出张量并启动 kernel。")
        out_names = []
        for idx in range(max(1, sig.ret_arity)):
            lines.append(
                f"    at::Tensor _out{idx} = at::empty({{0}}, at::TensorOptions().device(at::kPrivateUse1).dtype(at::kFloat));"
            )
            out_names.append(f"_out{idx}")
        ret_expr = out_names[0] if sig.ret_arity <= 1 else f"std::make_tuple({', '.join(out_names)})"
        lines += ["", f"    return {ret_expr};", "}", "", "}  // namespace ascend_kernel"]
        return "\n".join(lines) + "\n"

    for t in tensors:
        t_name = _safe_cpp_param(t.name)
        lines.append(f'    TORCH_CHECK({t_name}.is_contiguous(), "{sym}: {t_name} must be contiguous");')
    for p in unwired:
        lines.append(f"    // TODO: {p.name}({_SCHEMA_TYPE[p.kind]}) 未接入占位 kernel，请按算子语义接线")
    if sig.ret_arity > 1:
        lines.append("    // TODO: 多输出算子，请按 model.py 为每个输出分配正确 shape/dtype 并接入 kernel。")

    lines.append("")
    if sig.ret_arity <= 1:
        lines.append(f"    at::Tensor _output = at::empty_like({first});")
        out_names = ["_output"]
    else:
        out_names = [f"_out{idx}" for idx in range(sig.ret_arity)]
        for name in out_names:
            lines.append(f"    at::Tensor {name} = at::empty_like({first});")
    ret_expr = out_names[0] if sig.ret_arity <= 1 else f"std::make_tuple({', '.join(out_names)})"

    lines += [
        "",
        f"    int64_t _totalLength = {first}.numel();",
        "    if (_totalLength == 0) {",
        f"        return {ret_expr};",
        "    }",
        f"    int64_t _dtypeSize = {first}.element_size();",
        "",
        "    auto _ascendc_platform = platform_ascendc::PlatformAscendCManager::GetInstance();",
        "    int64_t _coreNum = static_cast<int64_t>(_ascendc_platform->GetCoreNumAiv());",
        "    if (_coreNum <= 0) { _coreNum = 1; }",
        "    uint64_t _ubSize = 0;",
        "    _ascendc_platform->GetCoreMemSize(platform_ascendc::CoreMemType::UB, _ubSize);",
        "",
        "    int64_t _totalLengthCore = (_totalLength + _coreNum - 1) / _coreNum;",
        "    int64_t _totalLengthCoreAlign = (_totalLengthCore + CACHE_LINE_BYTE_LENGTH - 1) /",
        "                                   CACHE_LINE_BYTE_LENGTH * CACHE_LINE_BYTE_LENGTH;",
        "",
        "    int64_t _usedCoreNum = (_totalLength + _totalLengthCoreAlign - 1) / _totalLengthCoreAlign;",
        "    int64_t _formerNum = _usedCoreNum - 1;",
        "    int64_t _formerLength = _totalLengthCoreAlign;",
        "    int64_t _tailLength = _totalLength - _formerNum * _formerLength;",
        "",
        f"    int64_t _bufferCoefficient = _dtypeSize * {buffer_slots};  // {n_inputs} 输入队列 + 1 输出队列 × BUFFER_NUM=2",
        "    if (_bufferCoefficient <= 0) { _bufferCoefficient = 1; }",
        "    int64_t _maxTileElements = static_cast<int64_t>(_ubSize) / _bufferCoefficient;",
        "    int64_t _alignElements = 32 / (_dtypeSize > 0 ? _dtypeSize : 1);",
        "    if (_alignElements <= 0) { _alignElements = 1; }",
        "    int64_t _tileLength = (_maxTileElements / _alignElements) * _alignElements;",
        "    if (_tileLength <= 0) { _tileLength = _alignElements; }",
        "",
        "    uint32_t _blockDim = static_cast<uint32_t>(_usedCoreNum);",
        "",
    ]

    exec_args = [_safe_cpp_param(t.name) for t in tensors] or [first]
    exec_args += [out_names[0], "_formerNum", "_formerLength", "_tailLength", "_tileLength", "_dtypeSize"]
    for p in scalars:
        p_name = _safe_cpp_param(p.name)
        if p.kind == "float":
            lines.append(f"    float _{p_name}_l = static_cast<float>({p_name});  // EXEC_KERNEL_CMD 要求具名左值")
            exec_args.append(f"_{p_name}_l")
        elif p.kind == "bool":
            lines.append(f"    int64_t _{p_name}_l = {p_name} ? 1 : 0;  // bool 用 int64_t 左值传递")
            exec_args.append(f"_{p_name}_l")
        else:
            exec_args.append(p_name)

    if scalars:
        lines.append("")
    lines += [
        f"    EXEC_KERNEL_CMD({sym}_kernel, _blockDim,",
        f"                    {', '.join(exec_args)});",
        "",
        f"    return {ret_expr};",
        "}",
        "",
        "}  // namespace ascend_kernel",
    ]
    return "\n".join(lines) + "\n"


def _render_op_kernel_cpp(sym: str, camel: str, sig: _OpSig, ordered: list[_Param]) -> str:
    n_inputs = sum(1 for p in ordered if p.kind == "tensor")
    if n_inputs == 0:
        n_inputs = 1
    scalars = [p for p in ordered if p.kind in _KERNEL_SCALAR]
    inputs = [(f"in{i}", f"inQueue{i}", f"in{i}Gm") for i in range(n_inputs)]
    scalar_decls = [(_safe_cpp_param(p.name), _KERNEL_SCALAR[p.kind]) for p in scalars]

    lines: list[str] = [
        f"// {sym} device kernel — 可编译占位骨架（默认恒等拷贝，请按 model.py 完整改写）",
        "// 注意：请根据算子实际类型（Vector / Cube / CV 融合 / Reduce / Scatter）改写数据搬运、",
        "// 计算流水、尾块保护（含 DataCopyPad 非对齐）、全部 dtype 分发（FP16/BF16/FP32/整型等）与同步。",
        '#include "kernel_operator.h"',
        "",
        "constexpr int32_t BUFFER_NUM = 2;",
        "",
        "template <typename T>",
        f"class Kernel{camel} {{",
        "public:",
        f"    __aicore__ inline Kernel{camel}() {{}}",
        "",
    ]

    init_params = [f"GM_ADDR {n}" for n, _, _ in inputs] + ["GM_ADDR y"]
    init_params += ["int64_t formerNum", "int64_t formerLength", "int64_t tailLength", "int64_t tileLength"]
    init_params += [f"{kt} {p_name}" for p_name, kt in scalar_decls]
    lines += [
        f"    __aicore__ inline void Init({', '.join(init_params[:4])},",
        f"                                {', '.join(init_params[4:])})",
        "    {",
        "        int64_t blockIdx = AscendC::GetBlockIdx();",
        "        if (blockIdx < formerNum) {",
        "            this->blockLength = formerLength;",
        "            int64_t offset = formerLength * blockIdx;",
    ]
    for n, _, gm in inputs:
        lines.append(f"            {gm}.SetGlobalBuffer((__gm__ T *){n} + offset, formerLength);")
    lines += [
        "            yGm.SetGlobalBuffer((__gm__ T *)y + offset, formerLength);",
        "        } else {",
        "            this->blockLength = tailLength;",
        "            int64_t tailIdx = blockIdx - formerNum;",
        "            int64_t offset = formerLength * formerNum + tailLength * tailIdx;",
    ]
    for n, _, gm in inputs:
        lines.append(f"            {gm}.SetGlobalBuffer((__gm__ T *){n} + offset, tailLength);")
    lines += [
        "            yGm.SetGlobalBuffer((__gm__ T *)y + offset, tailLength);",
        "        }",
        "        this->tileLength = tileLength;",
    ]
    for p_name, _ in scalar_decls:
        lines.append(f"        this->{p_name} = {p_name};")
    lines.append("")
    for _, q, _ in inputs:
        lines.append(f"        pipe.InitBuffer({q}, BUFFER_NUM, tileLength * sizeof(T));")
    lines += [
        "        pipe.InitBuffer(outQueueY, BUFFER_NUM, tileLength * sizeof(T));",
        "    }",
        "",
        "    __aicore__ inline void Process()",
        "    {",
        "        int64_t tileNum = (this->blockLength + this->tileLength - 1) / this->tileLength;",
        "        int64_t tailTileLength = this->blockLength - (tileNum - 1) * this->tileLength;",
        "        int64_t alignNum = 32 / static_cast<int64_t>(sizeof(T));",
        "        int64_t alignedTailLen = ((tailTileLength + alignNum - 1) / alignNum) * alignNum;",
        "",
        "        for (int64_t i = 0; i < tileNum - 1; ++i) {",
        "            CopyIn(i, this->tileLength);",
        "            Compute(i, this->tileLength);",
        "            CopyOut(i, this->tileLength);",
        "        }",
        "        if (tileNum > 0) {",
        "            CopyIn(tileNum - 1, alignedTailLen);",
        "            Compute(tileNum - 1, alignedTailLen);",
        "            CopyOut(tileNum - 1, alignedTailLen);",
        "        }",
        "    }",
        "",
        "private:",
        "    __aicore__ inline void CopyIn(int64_t progress, int64_t curTileLength)",
        "    {",
    ]
    for n, q, gm in inputs:
        lines += [
            f"        AscendC::LocalTensor<T> {n}Local = {q}.AllocTensor<T>();",
            f"        AscendC::DataCopy({n}Local, {gm}[progress * this->tileLength], curTileLength);",
            f"        {q}.EnQue({n}Local);",
        ]
    lines += [
        "    }",
        "",
        "    __aicore__ inline void Compute(int64_t progress, int64_t curTileLength)",
        "    {",
    ]
    for n, q, _ in inputs:
        lines.append(f"        AscendC::LocalTensor<T> {n}Local = {q}.DeQue<T>();")
    lines += [
        "        AscendC::LocalTensor<T> yLocal = outQueueY.AllocTensor<T>();",
        "",
        "        // TODO: 替换为本题算子计算逻辑（当前仅为可编译恒等拷贝占位）。",
        "        AscendC::DataCopy(yLocal, in0Local, curTileLength);",
        "",
        "        outQueueY.EnQue<T>(yLocal);",
    ]
    for n, q, _ in inputs:
        lines.append(f"        {q}.FreeTensor({n}Local);")
    lines += [
        "    }",
        "",
        "    __aicore__ inline void CopyOut(int64_t progress, int64_t curTileLength)",
        "    {",
        "        AscendC::LocalTensor<T> yLocal = outQueueY.DeQue<T>();",
        "        AscendC::DataCopy(yGm[progress * this->tileLength], yLocal, curTileLength);",
        "        outQueueY.FreeTensor(yLocal);",
        "    }",
        "",
        "private:",
        "    AscendC::TPipe pipe;",
    ]
    for _, q, _ in inputs:
        lines.append(f"    AscendC::TQue<AscendC::TPosition::VECIN, BUFFER_NUM> {q};")
    lines.append("    AscendC::TQue<AscendC::TPosition::VECOUT, BUFFER_NUM> outQueueY;")
    for _, _, gm in inputs:
        lines.append(f"    AscendC::GlobalTensor<T> {gm};")
    lines += [
        "    AscendC::GlobalTensor<T> yGm;",
        "    int64_t blockLength;",
        "    int64_t tileLength;",
    ]
    for p_name, kt in scalar_decls:
        lines.append(f"    {kt} {p_name};")
    lines += ["};", ""]

    gparams = [f"GM_ADDR {n}" for n, _, _ in inputs] + ["GM_ADDR y"]
    gparams += ["int64_t formerNum", "int64_t formerLength", "int64_t tailLength", "int64_t tileLength", "int64_t dtypeSize"]
    gparams += [f"{kt} {p_name}" for p_name, kt in scalar_decls]
    init_call = [n for n, _, _ in inputs] + [
        "y", "formerNum", "formerLength", "tailLength", "tileLength",
    ] + [p_name for p_name, _ in scalar_decls]
    lines += [
        f'extern "C" __global__ __aicore__ void {sym}_kernel(',
        f"    {', '.join(gparams[:2])},",
        f"    {', '.join(gparams[2:])})",
        "{",
        "    if (dtypeSize == 2) {",
        f"        Kernel{camel}<half> op;",
        f"        op.Init({', '.join(init_call)});",
        "        op.Process();",
        "    } else {",
        f"        Kernel{camel}<float> op;",
        f"        op.Init({', '.join(init_call)});",
        "        op.Process();",
        "    }",
        "}",
    ]
    return "\n".join(lines) + "\n"


def stage_skeleton_mechanism(target_dir: Path, op_name: str,
                             symbol: str | None = None) -> dict[str, object]:
    """Write ONLY the canonical build/packaging mechanism files for the verifier (`tests/task/skeleton/`):
    - `kernel/CMakeLists.txt`
    - `kernel/setup.py`
    - `kernel/utils/torch_kernel_helper.h`

    The verifier overlays these canonical mechanism files before compiling so that:
    - Compilation is always deterministic, Release-mode, and consistent with the pre-staged skeleton;
    - Agent edits/corruptions to `CMakeLists.txt`, `setup.py`, or `torch_kernel_helper.h` (e.g.
      injecting build-time side effects, forcing Debug, or breaking setup.py) cannot alter or bypass
      the verifier's build pipeline.
    """
    sym = symbol or op_symbol(op_name)
    files = {
        "kernel/CMakeLists.txt": _render_cmakelists(sym),
        "kernel/setup.py": _render_setup_py(sym),
        "kernel/utils/torch_kernel_helper.h": _render_torch_kernel_helper_h(),
    }
    for rel, content in files.items():
        dst = target_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    return {"op_name": op_name, "symbol": sym, "files": sorted(files)}


def stage_kernel_skeleton(
    target_dir: Path,
    op_name: str,
    reference_model: Path,
    public_json: Path | None = None,
) -> dict[str, object]:
    """Instantiate a ready-to-compile flat AscendC skeleton inside `target_dir` (`<env>/<op_name>/`).

    Files written (never overwriting existing files):
    - `model_new_ascendc.py`
    - `kernel/CMakeLists.txt`
    - `kernel/setup.py`
    - `kernel/ops.h`
    - `kernel/register.cpp`
    - `kernel/op_host/<sym>.cpp`
    - `kernel/op_kernel/<sym>_kernel.cpp`
    - `kernel/utils/torch_kernel_helper.h`
    """
    sym = op_symbol(op_name)
    camel = _camel(sym)
    sig = _extract_op_signature(reference_model, public_json)
    if sig is None:
        sig = _OpSig(fwd=[_Param("x", "tensor")], notes=["model.py 解析失败，已回退单张量占位签名"])
    ordered, schema_args, cpp_args = _ordered_params(sig)

    files = {
        "model_new_ascendc.py": _render_model_new(sym, sig),
        "kernel/CMakeLists.txt": _render_cmakelists(sym),
        "kernel/setup.py": _render_setup_py(sym),
        "kernel/ops.h": _render_ops_h(sym, sig, cpp_args),
        "kernel/register.cpp": _render_register_cpp(sym, sig, ordered, schema_args),
        f"kernel/op_host/{sym}.cpp": _render_op_host_cpp(sym, sig, ordered, cpp_args),
        f"kernel/op_kernel/{sym}_kernel.cpp": _render_op_kernel_cpp(sym, camel, sig, ordered),
        "kernel/utils/torch_kernel_helper.h": _render_torch_kernel_helper_h(),
    }

    for rel, content in files.items():
        dst = target_dir / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")

    return {
        "op_name": op_name,
        "symbol": sym,
        "fwd_params": len(sig.fwd),
        "init_params": len(sig.init),
        "ret_arity": sig.ret_arity,
        "notes": list(sig.notes),
    }


def stage_named_skeleton(
    target_dir: Path,
    op_name: str,
    symbol: str,
    reference_model: Path,
    public_json: Path | None = None,
) -> dict[str, object]:
    """Same skeleton as `stage_kernel_skeleton`, under a caller-chosen `symbol`.

    `op_symbol` sanitises the whole directory name, so `81_ForeachNeg` becomes `op_81_ForeachNeg`.
    A mode that already told the solver to use a different spelling cannot hand it a workspace named
    after another one: the solver would write `foreach_neg.cpp` while the pre-staged `ops.h` declared
    `op_81_ForeachNeg`, and the delivery could never link against what it was given. Every file here
    is therefore rendered with `symbol` instead.
    """
    camel = _camel(symbol)
    sig = _extract_op_signature(reference_model, public_json)
    if sig is None:
        sig = _OpSig(fwd=[_Param("x", "tensor")], notes=["model.py 解析失败，已回退单张量占位签名"])
    ordered, schema_args, cpp_args = _ordered_params(sig)

    files = {
        "model_new_ascendc.py": _render_model_new(symbol, sig),
        "kernel/CMakeLists.txt": _render_cmakelists(symbol),
        "kernel/setup.py": _render_setup_py(symbol),
        "kernel/ops.h": _render_ops_h(symbol, sig, cpp_args),
        "kernel/register.cpp": _render_register_cpp(symbol, sig, ordered, schema_args),
        f"kernel/op_host/{symbol}.cpp": _render_op_host_cpp(symbol, sig, ordered, cpp_args),
        f"kernel/op_kernel/{symbol}_kernel.cpp": _render_op_kernel_cpp(symbol, camel, sig, ordered),
        "kernel/utils/torch_kernel_helper.h": _render_torch_kernel_helper_h(),
    }
    for rel, content in files.items():
        dst = target_dir / rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(content, encoding="utf-8")
    return {"op_name": op_name, "symbol": symbol, "files": sorted(files)}
