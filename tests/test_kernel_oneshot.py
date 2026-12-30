"""The single-shot mode: the brief, the scaffold, the compile probe, and the accuracy gate.

Two things have to hold or the port is wrong in a way no amount of sampling would reveal:

  * the brief carries the reference implementation's text — same values in the same places. It is
    that text plus exactly one addition, the compile-probe section, which tells the solver to build
    before paying for an evaluation. Nothing of the reference's is dropped;
  * the two boilerplate files the brief says are already generated are the ones the vendored
    generator actually emits, because the verifier compiles them and a symbol mismatch fails to
    link.

The reference implementation is not part of this repository, so the expected values below are
recorded from it rather than recomputed here.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from conftest import config

from trajevo.production import kernel, kernel_oneshot

ASSETS = Path(__file__).resolve().parents[1] / "src/trajevo/resources"
LEVEL = "level2"

# A spec in the benchmark's shape: `Model` annotated over a list, a module-level op function with
# full annotations, and a numeric prefix that the two spellings disagree about.
SPEC = '''from typing import List

import torch
import torch.nn as nn


def foreachneg(inputs: List[torch.Tensor]) -> List[torch.Tensor]:
    return [torch.neg(x) for x in inputs]


class Model(nn.Module):
    def forward(self, inputs: List[torch.Tensor]) -> List[torch.Tensor]:
        return foreachneg(inputs)


def get_input_groups():
    return []


def get_init_inputs():
    return []
'''
SPEC_CASES = '{"case_id": "0", "shape": "[4, 64]", "dtype": "float16"}\n'


def benchmark(tmp_path: Path, name: str = "81_ForeachNeg") -> Path:
    """A seed directory for one operator.

    The spec's callable is named after the operator so the generator resolves a signature from
    annotations (its primary path) rather than falling back to `Model.forward`'s names, which would
    make every operator look alike and hide a symbol mismatch.
    """
    directory = tmp_path / LEVEL
    directory.mkdir(parents=True, exist_ok=True)
    stem = name.split("_", 1)[-1]
    callable_name = re.sub(r"[^0-9A-Za-z]", "", stem).lower()
    (directory / f"{name}.py").write_text(
        SPEC.replace("foreachneg", callable_name), encoding="utf-8")
    (directory / f"{name}.json").write_text(SPEC_CASES, encoding="utf-8")
    return directory


def staged(tmp_path: Path, name: str) -> Path:
    """A workspace whose generated pair a brief can quote back, built as `package` builds it."""
    from trajevo.production import kernel_skeleton
    op_dir = tmp_path / "ws" / name
    op_dir.mkdir(parents=True, exist_ok=True)
    spec = benchmark(tmp_path, name=name) / f"{name}.py"
    kernel_skeleton.stage_named_skeleton(
        op_dir, name, kernel_oneshot.op_snake(name), spec,
        public_json=(spec.parent / f"{name}.json"))
    return op_dir


def one(settings) -> Path:
    return settings


def test_the_brief_matches_the_reference_for_the_same_operator(tmp_path):
    """Everything the prompt is made of, in the brief's order and spelling."""
    spec = benchmark(tmp_path) / "81_ForeachNeg.py"
    text = kernel_oneshot.brief("81_ForeachNeg", spec, [spec.with_suffix(".json")], [spec],
                                level=LEVEL, workspace=staged(tmp_path, "81_ForeachNeg"))

    # One spelling throughout: the files, the symbol the note quotes, and the registration.
    assert "===== FILE: kernel/op_kernel/foreach_neg.cpp =====" in text
    assert "===== FILE: kernel/op_host/foreach_neg.cpp =====" in text
    assert "===== FILE: model_new_ascendc.py =====" in text
    assert 'm.def("foreach_neg(' in text

    # The four sections the brief always carries, in its order.
    order = ["## 输出契约", "## 目标算子", "## 硬件与工程知识库", "## 参考实现", "## 要求"]
    positions = [text.index(heading) for heading in order]
    assert positions == sorted(positions)

    # The worked examples render with their file bodies, and the contract closes with its newline.
    assert "### 例 2_AddCustom" in text and "### 例 139_RmsNorm" in text
    assert "--- FILE: kernel/op_host/add_custom.cpp ---" in text
    assert "该情况单独评审，不得默认退化为 host 实现。\n\n1. 一次生成全部 5 个文件" in text


def test_the_probe_section_is_the_briefs_only_departure_from_the_reference(tmp_path):
    """Everything the reference's brief says survives verbatim; the probe section is added after it.

    This is what keeps "the same text, plus a compile-first instruction" honest as the brief is
    edited: the reference's own requirements block has to stay intact and in order.
    """
    spec = benchmark(tmp_path) / "81_ForeachNeg.py"
    text = kernel_oneshot.brief("81_ForeachNeg", spec, [spec.with_suffix(".json")], [spec],
                                level=LEVEL, workspace=staged(tmp_path, "81_ForeachNeg"))
    reference_tail = (
        "该情况单独评审，不得默认退化为 host 实现。\n\n"
        "1. 一次生成全部 5 个文件，直接给最终代码；假设所有输入已 contiguous。\n"
        "2. 覆盖 bench.py 支持的全部 dtype 分支"
    )
    assert reference_tail in text
    # The addition sits after the reference's requirements, never replacing any of them.
    assert text.index("5. register.cpp 的 schema 字符串") < text.index("## 动手前先编译")
    assert "build_probe.py --dir ." in text
    assert "BUILD_PROBE: OK|FAIL" in text


def test_the_brief_names_the_case_rows_it_was_given(tmp_path):
    directory = benchmark(tmp_path)
    spec = directory / "81_ForeachNeg.py"
    rows = kernel_oneshot.brief("81_ForeachNeg", spec, [spec.with_suffix(".json")], [spec],
                                level=LEVEL)
    assert '"case_id": "0"' in rows
    assert "(no cases)" not in rows


def test_a_completion_is_split_on_its_markers_and_only_known_files_are_kept(tmp_path):
    text = (
        "here you go\n"
        "===== FILE: kernel/op_kernel/foreach_neg.cpp =====\n// device\n"
        "===== FILE: kernel/op_host/foreach_neg.cpp =====\n// host\n"
        "===== FILE: model_new_ascendc.py =====\nimport torch\n</final>\n"
        "===== FILE: notes.txt =====\nnot a delivered file\n"
    )
    files = kernel_oneshot.parse_candidate(text, "81_ForeachNeg")
    assert sorted(files) == [
        "kernel/op_host/foreach_neg.cpp",
        "kernel/op_kernel/foreach_neg.cpp",
        "model_new_ascendc.py",
    ]
    # The trailer the model leaked into the body is dropped; the code is otherwise untouched.
    assert files["model_new_ascendc.py"].strip() == "import torch"


def test_the_scaffold_matches_the_reference_and_falls_back_to_the_model(tmp_path):
    spec = benchmark(tmp_path) / "81_ForeachNeg.py"
    mine = {"kernel/ops.h": "// model's own\n", "kernel/register.cpp": "// model's own\n"}
    filled = kernel_oneshot.complete_with_scaffold("81_ForeachNeg", spec, dict(mine))

    # The signature comes from the annotated module-level function, not from `Model.forward`'s
    # names — but the symbol is the brief's spelling, not the generator's (`foreachneg`).
    assert "at::Tensor foreach_neg(at::TensorList inputs);" in filled["kernel/ops.h"]
    assert 'm.def("foreach_neg(Tensor[] inputs) -> Tensor");' in filled["kernel/register.cpp"]

    # A spec whose signature cannot be derived keeps whatever the model produced.
    unparseable = tmp_path / LEVEL / "broken.py"
    unparseable.write_text("this is not python(\n", encoding="utf-8")
    kept = kernel_oneshot.complete_with_scaffold("broken", unparseable, dict(mine))
    assert kept == mine


def test_one_spelling_reaches_the_brief_the_files_and_the_registration(tmp_path):
    """A delivery that registers one name and calls another loads fine and fails at call time.

    The probe cannot see it either, since nothing is ever invoked during a build. So the name the
    brief asks the files to use, the symbol the generated pair declares and registers, and the name
    the solver is told to call all have to be the same string — for every operator, including the
    ones whose camel-case split differs from a plain lower-casing (`ForeachNeg` -> `foreach_neg`).
    """
    for name in ("81_ForeachNeg", "2_BasicMatmul", "5_Addcmul"):
        spec = benchmark(tmp_path, name=name) / f"{name}.py"
        symbol = kernel_oneshot.op_snake(name)
        text = kernel_oneshot.brief(name, spec, [], [], level=LEVEL,
                                workspace=staged(tmp_path, name))
        filled = kernel_oneshot.complete_with_scaffold(name, spec, {})

        assert f"kernel/op_host/{symbol}.cpp" in text, name
        assert filled["kernel/ops.h"].count(f" {symbol}(") >= 1, name
        assert f'm.def("{symbol}(' in filled["kernel/register.cpp"], name
        # The note quotes the real declaration, not a `(...)` placeholder.
        assert f"at::Tensor {symbol}(" in text, name


def test_oneshot_packaging_stages_the_brief_and_the_precision_gate(tmp_path):
    operator = kernel.operators(benchmark(tmp_path))[0]
    settings = config(kernel={"instruction_mode": "oneshot",
                              "sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8"}})
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings)

    instruction = (task / "instruction.md").read_text(encoding="utf-8")
    assert "## 硬件与工程知识库" in instruction          # the single-shot brief, not TrajEvo's
    assert "预初始化的算子工程目录" not in instruction     # TrajEvo's own brief did not render

    # The compile probe rides along with the operator, and the brief tells the solver to run it
    # before paying for an evaluation.
    assert (task / "environment/81_ForeachNeg/build_probe.py").is_file()
    assert (task / "environment/81_ForeachNeg/build_errors.py").is_file()
    assert "build_probe.py" in instruction

    # …and so do the two tools the solver can drive itself: the evaluator that classifies a failure
    # instead of handing back a log, and the probe that says whether the local API docs are
    # reachable. Neither is named in the brief — they are there to be found by a solver that looks.
    for name in ("eval_op.py", "check_docs.py"):
        assert (task / "environment/81_ForeachNeg" / name).is_file(), name
        assert name not in instruction, name

    # `eval_op.py` drives the solver-side verification, so it must ship with the same
    # measure/cases/compare modules the verifier uses (only public_cases.json differs).
    env_eval = task / "environment/81_ForeachNeg/eval"
    # The verifier's canonical build mechanism must use the same scaffold symbol as the solver
    # workspace (`foreach_neg`, not the directory-derived `op_81_ForeachNeg`), otherwise the
    # verifier builds `<wrong>_ext.so` while model_new_ascendc.py loads `foreach_neg_ext`.
    for rel in ("kernel/CMakeLists.txt", "kernel/setup.py", "kernel/utils/torch_kernel_helper.h"):
        assert (task / "tests/task/skeleton" / rel).read_bytes() == (
            task / "environment/81_ForeachNeg" / rel
        ).read_bytes(), rel
    assert (env_eval / "evaluate_ascendc.sh").is_file()
    for name in ("measure.py", "cases.py", "compare.py", "verify_cannbench_precision.py",
                 "evaluate_accuracy.sh", "operator_type"):
        assert (env_eval / name).is_file(), name
    assert "verify_cannbench_precision.py" in (env_eval / "evaluate_ascendc.sh").read_text(encoding="utf-8")
    # The solver keeps the same accuracy pre-gate script as the verifier's tests/eval stage.
    assert (env_eval / "evaluate_accuracy.sh").read_bytes() == (
        ASSETS / "kernel/eval/evaluate_ascendc.sh"
    ).read_bytes()
    assert "_accuracy_gate" in (env_eval / "verify_cannbench_precision.py").read_text(encoding="utf-8")
    assert (task / "environment/81_ForeachNeg/public_cases.json").is_file()
    assert (task / "environment/81_ForeachNeg/speedup.json").read_text(encoding="utf-8") == (
        task / "tests/task/speedup.json"
    ).read_text(encoding="utf-8")
    # Byte-for-byte same judge modules as the verifier.
    for name in ("measure.py", "cases.py", "compare.py"):
        assert (env_eval / name).read_bytes() == (task / "tests" / name).read_bytes()

    # The brief closes the outside as a source of truth: an agent that can read the toolchain will
    # spend a session grepping it instead of writing the operator.
    assert "## 信息边界（硬性）" in instruction
    assert "/usr/local/Ascend" in instruction

    # No CANNBot workflow for the agent to explore: the brief is the whole of what it knows.
    assert not (task / "environment/CLAUDE.md").exists()
    assert not (task / "environment/.cannbot").exists()
    assert not (task / "environment/eval/verify_cannbench_precision.py").exists()

    # The accuracy check ships beside the verifier, and the marker tells `verify.py` to run it.
    marker = json.loads((task / "tests/task/accuracy.json").read_text(encoding="utf-8"))
    assert marker["enabled"] is True and marker["soc_version"] == "Ascend910B2"
    for name in ("evaluate_ascendc.sh", "verification_ascendc.py", "msprof_perf_summary.py"):
        assert (task / "tests/eval" / name).is_file(), name
    # Both the solver workspace and the verifier carry the same grad-aware accuracy script:
    # the reference runs with autograd enabled, the candidate stays under no_grad.
    for place in (task / "environment/81_ForeachNeg/eval", task / "tests/eval"):
        script = (place / "verification_ascendc.py").read_text(encoding="utf-8")
        assert "with torch.enable_grad():" in script
        assert "with torch.no_grad():" in script


def test_the_workspace_is_named_the_way_the_brief_tells_the_solver_to_name_it(tmp_path):
    """The pre-staged skeleton has to carry the brief's symbol, not one the directory implies.

    `kernel_skeleton.op_symbol` sanitises the whole name (`81_ForeachNeg` -> `op_81_ForeachNeg`).
    Handing that to a solver told to write `foreach_neg.cpp` leaves an `ops.h` nobody can link
    against, and the failure only shows up as a symbol the delivery never declared.
    """
    operator = kernel.operators(benchmark(tmp_path))[0]
    settings = config(kernel={"instruction_mode": "oneshot",
                              "sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8"}})
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings)
    workspace = task / "environment" / operator.name

    symbol = kernel_oneshot.op_snake(operator.name)
    register = (workspace / "kernel/register.cpp").read_text(encoding="utf-8")
    assert f'm.def("{symbol}(' in register
    assert (workspace / "kernel/op_host" / f"{symbol}.cpp").is_file()
    assert f"kernel/op_host/{symbol}.cpp" in (task / "instruction.md").read_text(encoding="utf-8")


def test_the_brief_quotes_the_declaration_its_workspace_actually_has(tmp_path):
    """The signature the brief tells the solver to implement must be the one already on disk.

    The two are derived by different code — the workspace by `kernel_skeleton`, the note by the
    vendored generator — and they disagree on a parameter `model.py` annotates loosely (`value` is
    a Tensor there, which the generator's name heuristic calls `float`). Quoting the staged file is
    what keeps the promise and the file from drifting apart.
    """
    operator = kernel.operators(benchmark(tmp_path))[0]
    settings = config(kernel={"instruction_mode": "oneshot",
                              "sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8"}})
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings)
    workspace = task / "environment" / operator.name

    symbol = kernel_oneshot.op_snake(operator.name)

    def declarations(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines()
                if kernel_oneshot.DECLARATION.match(line.strip()) and f" {symbol}(" in line]

    staged = declarations((workspace / "kernel/ops.h").read_text(encoding="utf-8"))
    quoted = declarations((task / "instruction.md").read_text(encoding="utf-8"))
    assert staged, "the staged ops.h declares nothing"
    assert quoted == staged[:1], (quoted, staged[:1])

    # And the registration the brief shows is the one on disk.
    schema = [line.strip() for line in
              (workspace / "kernel/register.cpp").read_text(encoding="utf-8").splitlines()
              if "m.def" in line and symbol in line][0]
    assert schema.split("m.def(", 1)[1].rstrip(";") in (task / "instruction.md").read_text(
        encoding="utf-8")


def test_a_tensor_list_parameter_is_declared_as_tensors(tmp_path):
    """`List[torch.Tensor]` is a tensor list, not an int list.

    Reading every container annotation as `int[]` declares the wrong schema — and the host skeleton
    then treats the operator as scalar-driven and emits no kernel launch at all, so the built
    shared object contains nothing and fails to link. The parametrisation here is the one that
    regressed.
    """
    from trajevo.production import kernel_skeleton
    spec = benchmark(tmp_path) / "81_ForeachNeg.py"
    sig = kernel_skeleton._extract_op_signature(spec, spec.with_suffix(".json"))
    assert [(p.name, p.kind) for p in sig.fwd] == [("inputs", "tensor[]")]
    _, schema_args, cpp_args = kernel_skeleton._ordered_params(sig)
    assert schema_args == "Tensor[] inputs"
    assert cpp_args == "at::TensorList inputs"


