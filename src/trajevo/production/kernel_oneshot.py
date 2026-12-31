"""The single-shot brief for an imported operator.

A single-shot brief gives the model one operator, one prompt and one completion. The prompt is
everything the model sees — the benchmark spec, its case rows, a 910B2 hardware/engineering
knowledge base, two worked examples of the same file layout, and the implementation contract — and
the answer is a fixed set of files, one per marker line.

This module reproduces that brief. What it deliberately does *not* reproduce is a single-shot
runner's control flow (one sample, a compile-only probe, repair rounds): the solver here is still
TrajEvo's agent, and only its brief changes. The brief therefore has to say exactly what the model
needs, because nothing else in the loop is going to fill the gap.

The replacement values (`{{OP_SPEC}}`, `{{CASES}}`, …) are read from the same kind of source: the
benchmark `.py` beside `.json` for the operator being solved.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

BRIEF_DIR = Path(__file__).resolve().parent.parent / "resources" / "kernel"


def _scaffold_module():
    """The vendored `scaffold.py` beside the brief.

    It is imported by path rather than by package because it is a standalone script upstream, and
    keeping it byte-identical apart from the path hook is the point: the `ops.h` / `register.cpp`
    pair the brief describes has to be the pair this module actually generates.
    """
    name = "trajevo_oneshot_scaffold"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, BRIEF_DIR / "scaffold.py")
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {BRIEF_DIR / 'scaffold.py'}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

FILE_MARKER = re.compile(r"={3,}\s*FILE:\s*(\S+)\s*={3,}")
# Protocol trailers a model leaks into a file body. Only whole lines that consist solely of a tag
# or sentinel are dropped, so legitimate code is never touched.
TRAILER_LINE = re.compile(
    r"^\s*(?:"
    r"</?\s*[A-Za-z_｜][A-Za-z0-9_\-｜]*(?:[\s｜][^<>]*)?/?>\s*"
    r"|={3,}\s*(?:END|STOP|OUTPUT_END)(?:\s+OF\s+[A-Z ]+)?\s*={3,}\s*"
    r")\s*$",
)

# The files the model is asked for. `ops.h` and `register.cpp` are derived from the signature
# instead: they are pure boilerplate whose only variable is the parameter list, and asking for them
# from the model buys two failure modes for nothing — a hand-written kernel that drifts out of sync
# with the rest of the bundle, and a schema string whose argument list does not match the host call.
GEN_FILE_KEYS = [
    "kernel/op_kernel/{op}.cpp",
    "kernel/op_host/{op}.cpp",
    "kernel/ops.h",
    "kernel/register.cpp",
    "model_new_ascendc.py",
]
SCAFFOLD_FILES = ["kernel/ops.h", "kernel/register.cpp"]
MODEL_FILE_KEYS = [key for key in GEN_FILE_KEYS if key.format(op="x") not in SCAFFOLD_FILES]


def op_snake(op_name: str) -> str:
    """The single spelling of this operator: `81_ForeachNeg` -> `foreach_neg`.

    It names the files the brief asks for, the marker lines, the `_ext` target, the symbol the
    generated `ops.h` / `register.cpp` declare and register, and the name `model_new_ascendc.py`
    calls through `torch.ops.npu.<name>`.

    These have to be one spelling. The vendored generator derives its own (`scaffold.op_snake` only
    strips the numeric prefix, so it would say `foreachneg`), and a delivery that carries one name in
    `register.cpp` and another in `model_new_ascendc.py` loads fine and then fails at call time with
    an unregistered operator — the compile probe cannot see it, because nothing is ever called. So
    `complete_with_scaffold` renders the pair with *this* symbol rather than letting the generator
    pick one.
    """
    core = re.sub(r"^\d+_", "", op_name)
    first = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", core)
    second = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", first)
    return second.lower()


def op_title(op_name: str) -> str:
    return "".join(part.capitalize() for part in op_snake(op_name).split("_"))


def _knowledge() -> str:
    return (BRIEF_DIR / "KNOWLEDGE_910B2.md").read_text(encoding="utf-8")


def _contract() -> str:
    # Kept trailing-newline-intact: the contract ends with one, and that newline is what separates
    # its last clause from the numbered requirements that follow it.
    return (BRIEF_DIR / "IMPL_CONTRACT.md").read_text(encoding="utf-8")


def _render_examples() -> list[str]:
    """The two worked examples, rendered in the brief's own format."""
    catalog = json.loads((BRIEF_DIR / "examples.json").read_text(encoding="utf-8"))
    rendered: list[str] = []
    for example in catalog["examples"]:
        directory = BRIEF_DIR / "examples" / example["dir"]
        parts = [
            f"### 例 {example['op']} (level={example['level']}, snake={example['snake']})",
            "算子描述（bench.py，与你要读的任务同格式）：",
            "```python",
            (directory / "bench.py").read_text(encoding="utf-8"),
            "```",
            "完整实现（成功通过全部精度/性能评测）：",
        ]
        for name in example["files"]:
            if not (name.startswith("kernel/") or name == "model_new_ascendc.py"):
                continue
            source = directory / name
            if not source.is_file():
                continue
            fence = "```cpp" if name.endswith((".cpp", ".h")) else "```python"
            parts += [f"--- FILE: {name} ---", fence, source.read_text(encoding="utf-8"), "```"]
        rendered.append("\n".join(parts))
    return rendered


DECLARATION = re.compile(r"^(?:at::Tensor|std::[^ ]+)\s+\w+\s*\(.*\)\s*;$")
SCHEMA = re.compile(r'^\s*m\.def\("(.+)"\);\s*$')


def _scaffold_note(workspace: Path, operator: str) -> str:
    """What is already generated, quoted from the files that were actually generated.

    The note used to re-derive the signature through the vendored generator, which resolves types
    differently from the skeleton that stages the workspace: `model.py` annotates `value` as a
    Tensor, so the generator's name heuristic said `float value` while the staged `ops.h` said
    `const at::Tensor &value`. The solver was told to implement a signature that no file in its
    workspace declared. Quoting the staged files makes that impossible — there is nothing left to
    disagree with.
    """
    symbol = op_snake(operator)
    declaration = f"at::Tensor {symbol}(...);"
    schema = f'm.def("{symbol}(...) -> Tensor");'
    ops_h = workspace / "kernel" / "ops.h"
    register = workspace / "kernel" / "register.cpp"
    if ops_h.is_file():
        for line in ops_h.read_text(encoding="utf-8", errors="replace").splitlines():
            if DECLARATION.match(line.strip()):
                declaration = line.strip()
                break
    if register.is_file():
        for line in register.read_text(encoding="utf-8", errors="replace").splitlines():
            found = SCHEMA.match(line)
            if found:
                schema = f'm.def("{found.group(1)}");'
                break
    return (
        "\n## 已自动生成的脚手架（不要输出这两个文件）\n"
        "`kernel/ops.h` 与 `kernel/register.cpp` 已按算子签名预置在工作区，内容为：\n"
        "```cpp\n"
        f"{declaration}\n"
        f"{schema}\n"
        "```\n"
        f"你的 `kernel/op_host/{symbol}.cpp` 必须实现 **完全相同的签名**"
        "（参数名/顺序/类型一致），否则链接或派发失败。\n"
    )


def _case_rows(cases: list[Path]) -> str:
    """The `.json` rows of the operator's cases, one case per line.

    The benchmark keeps a `<op>.json` beside `<op>.py`; the prepared suite keeps its rows in
    `prepared_cases.json`, and the public subset in the `<op>.json` / `model.json` filenames the
    reference opens. Whichever exists first is what the model is shown, and the rows are exactly
    the case data the verifier will judge against.
    """
    for path in cases:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        rows = [line for line in text.splitlines() if line.strip().startswith("{")]
        if rows:
            return "\n".join(rows)
    return "(no cases)"


def _bench_py(reference: Path, public_cases: list[Path]) -> str:
    """The operator description: `Model` plus its input generation, from the benchmark source."""
    if reference.is_file():
        return reference.read_text(encoding="utf-8", errors="replace")
    for path in public_cases:
        if path.suffix == ".py" and path.is_file():
            return path.read_text(encoding="utf-8", errors="replace")
    return "(no operator description)"


def brief(operator: str, reference: Path, cases: list[Path], public_cases: list[Path],
          level: str = "", workspace: Path | None = None) -> str:
    """The prompt for one operator, in the single-shot brief's format.

    `operator` is the benchmark name (`5_Addcmul`), `reference` its `model.py`, `cases` the case
    files that carry the rows, `public_cases` the public subset staged in the workspace, and
    `workspace` the directory whose generated `ops.h` / `register.cpp` the brief quotes back.
    """
    snake = op_snake(operator)
    title = op_title(operator)
    contract = _contract()
    spec = _bench_py(reference, public_cases)
    rows = _case_rows(cases)
    knowledge = _knowledge()
    examples = "\n\n".join(_render_examples())
    scaffold_note = _scaffold_note(workspace, operator) if workspace else ""
    output_files = [key.format(op=snake) for key in MODEL_FILE_KEYS]
    output_markers = "\n".join(f"===== FILE: {path} =====\n<完整文件内容>" for path in output_files)
    out_files = "\n".join(f"- {path}" for path in output_files)
    level_text = f"level={level}" if level else "level=?"

    return f"""你是华为昇腾 AscendC 资深算子开发工程师（目标硬件 Ascend 910B2）。
任务：为下面这个算子编写完整的 AscendC 自定义算子实现（torch-extension 工程结构）。

## 输出契约（严格遵守）
只输出以下 {len(output_files)} 个文件，每个文件用标记行包围，标记行外不允许任何其它内容（不许解释、不许总结）：

{output_markers}

输出文件清单：
{out_files}
{scaffold_note}
CMakeLists.txt / setup.py / utils/torch_kernel_helper.h 已由工程预置（占位符 {snake} 已替换），你不用生成。
工程编译方式：cmake+make 生成 {snake}_ext*.so，import 时注册 torch.ops.npu.{snake}。
文件名/目标名/入口函数必须全部使用 `{snake}`（与上面完全一致，否则链接失败）。

## 目标算子（{level_text}, op={operator}, snake={snake}, title={title}）

bench.py（算子描述：Model 参考实现 + get_inputs 测试生成逻辑）：
```python
{spec}
```

测试用例（.json 每行一 case：shape + dtype；你的实现必须覆盖所有 dtype/shape）：
```jsonl
{rows}
```

## 硬件与工程知识库（写代码前通读，写完按 §9 自查）

{knowledge}

## 参考实现（worked examples，结构完全同构，可类比改写）

{examples}

## 要求
{contract}
1. 请按开头的「输出文件清单」一次给出 {len(output_files)} 个文件的完整代码。工作区已提供 `kernel/ops.h` 和 `kernel/register.cpp`，请勿重复输出。假设所有输入已 contiguous。
2. 覆盖 bench.py 支持的全部 dtype 分支（int64 不支持向量原语→用 Cast/标量方案，布尔输出走 uint8+Cast）。
3. 精度优先（fp16 阈值 2^-10，中间累加用 float32），其次性能（双缓冲、按 GetCoreNumAiv 切分）。
4. tail（非对齐尾部）必须处理；DataCopyPad 的 blockLen 单位是字节。
5. register.cpp 的 schema 字符串参数名/顺序与 ops.h、op_host 的调用、op_kernel 入口形参一一对应。

## 动手前先编译，别拿完整评测当编译器

一次完整评测要几分钟，一次编译只要几秒。写完代码先在当前目录跑一次编译探针：

```bash
python3 build_probe.py --dir .
```

它会 `cmake` + `make`，再真的把生成的 `.so` `load_library` 一遍（schema 不匹配、undefined
symbol 这类问题 `make` 不报、加载才报），失败时只打印**关键错误**（`文件:行: 消息`，make 的
目录进出和重复构建噪音已去掉），最后一行是 `BUILD_PROBE: OK|FAIL`。

`FAIL` 就照着那几条关键错误改，改完再跑，直到 `OK` 再去跑完整评测。**同一条错误连续两轮
出现，说明上一次改法没生效——换思路，回读知识库对应条目，不要重复同一处改动。**

自测精度用 skill 包里的 `evaluate_ascendc.sh`（路径见知识库），它跑的是和最终判分同一套
cann-bench 对齐判据（整体 MERE/MARE + normal/small/cancel 区域兜底），通过了再交付。

## 信息边界（硬性）

**禁止到 `/usr/local/Ascend`、CANN 工具链或系统任何其它位置检索源码、头文件、示例或文档。**
本项目已经提供你需要的全部材料：上面的知识库、worked examples、算子规格与用例。

**只能使用上文已有的知识与实现。** 遇到不熟悉的 API，按知识库和范例中出现的写法处理；
确实没有覆盖的，选最保守、最常见的写法，并在 `model_new_ascendc.py` 顶部注明该处未经核实。
"""


def _strip_fence(body: str) -> str:
    text = body.strip("\n")
    if not text.startswith("```"):
        return body
    lines = text.splitlines()
    lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines) + "\n"


def strip_trailers(body: str) -> tuple[str, int]:
    """Drop protocol trailers the model leaked into a file body. Returns (body, n_removed)."""
    kept: list[str] = []
    removed = 0
    for line in body.splitlines(keepends=True):
        if TRAILER_LINE.match(line):
            removed += 1
            continue
        kept.append(line)
    return "".join(kept), removed


def parse_candidate(text: str, operator: str) -> dict[str, str]:
    """Split a completion into its files on the marker lines.

    Only the five known paths are accepted (`{op}` already substituted by the caller's snake), so a
    stray `===== FILE: notes.txt =====` cannot become a delivered file.
    """
    snake = op_snake(operator)
    allowed = {key.format(op=snake) for key in GEN_FILE_KEYS}
    files: dict[str, str] = {}
    matches = list(FILE_MARKER.finditer(text))
    for index, match in enumerate(matches):
        name = match.group(1).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end]
        if not body.strip():
            continue
        body = _strip_fence(body)
        body, _removed = strip_trailers(body)
        if name in allowed or name in SCAFFOLD_FILES:
            files[name] = body
    return files


def complete_with_scaffold(operator: str, reference: Path,
                           files: dict[str, str]) -> dict[str, str]:
    """Fill in the deterministic boilerplate the model was not asked to write.

    Falls back to whatever the model produced when the signature cannot be derived: an unparseable
    operator behaves exactly as it did before the scaffold existed.

    The symbol is forced to `op_snake(operator)` — the same one the brief asked the model to use —
    rather than whatever the generator derives. See `op_snake` for why the two must not diverge.
    """
    out = dict(files)
    scaffold = _scaffold_module()
    try:
        sig = scaffold.build_signature(operator, base=reference)
    except Exception:
        return out
    if not sig:
        return out
    sig = {**sig, "snake": op_snake(operator)}
    try:
        out["kernel/ops.h"] = scaffold.render_ops_h(sig)
        out["kernel/register.cpp"] = scaffold.render_register(sig)
    except Exception:
        return out
    return out


def bench_level(reference: Path) -> str:
    """Which benchmark level the operator came from, as the workspace notes it."""
    marker = reference.parent / "level"
    if marker.is_file():
        return marker.read_text(encoding="utf-8").strip()
    for parent in reference.parents:
        if parent.name.startswith("level") and parent.name[5:].isdigit():
            return parent.name
    return ""


__all__ = [
    "GEN_FILE_KEYS",
    "MODEL_FILE_KEYS",
    "SCAFFOLD_FILES",
    "bench_level",
    "brief",
    "complete_with_scaffold",
    "op_snake",
    "op_title",
    "parse_candidate",
    "strip_trailers",
]
