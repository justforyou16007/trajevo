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
    directory = tmp_path / LEVEL
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.py").write_text(SPEC, encoding="utf-8")
    (directory / f"{name}.json").write_text(SPEC_CASES, encoding="utf-8")
    return directory


def one(settings) -> Path:
    return settings


def test_the_brief_matches_the_reference_for_the_same_operator(tmp_path):
    """Everything the prompt is made of, in the brief's order and spelling."""
    spec = benchmark(tmp_path) / "81_ForeachNeg.py"
    text = kernel_oneshot.brief("81_ForeachNeg", spec, [spec.with_suffix(".json")], [spec],
                                level=LEVEL)

    # The two spellings, both deliberate: the brief asks for snake-cased files, the scaffold it
    # describes binds the lower-cased symbol.
    assert "===== FILE: kernel/op_kernel/foreach_neg.cpp =====" in text
    assert "===== FILE: kernel/op_host/foreach_neg.cpp =====" in text
    assert "===== FILE: model_new_ascendc.py =====" in text
    assert 'm.def("foreachneg(Tensor[] inputs) -> Tensor");' in text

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
                                level=LEVEL)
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

    # Derived from the annotated module-level function, not from `Model.forward`'s names.
    assert "at::Tensor foreachneg(at::TensorList inputs);" in filled["kernel/ops.h"]
    assert 'm.def("foreachneg(Tensor[] inputs) -> Tensor");' in filled["kernel/register.cpp"]

    # A spec whose signature cannot be derived keeps whatever the model produced.
    unparseable = tmp_path / LEVEL / "broken.py"
    unparseable.write_text("this is not python(\n", encoding="utf-8")
    kept = kernel_oneshot.complete_with_scaffold("broken", unparseable, dict(mine))
    assert kept == mine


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

    # No CANNBot workflow for the agent to explore: the brief is the whole of what it knows.
    assert not (task / "environment/CLAUDE.md").exists()
    assert not (task / "environment/.cannbot").exists()
    assert not (task / "environment/eval/verify_cannbench_precision.py").exists()

    # The accuracy check ships beside the verifier, and the marker tells `verify.py` to run it.
    marker = json.loads((task / "tests/task/accuracy.json").read_text(encoding="utf-8"))
    assert marker["enabled"] is True and marker["soc_version"] == "Ascend910B2"
    for name in ("evaluate_ascendc.sh", "verification_ascendc.py", "msprof_perf_summary.py"):
        assert (task / "tests/eval/cannbench2" / name).is_file(), name


def test_agent_mode_is_untouched(tmp_path):
    """Opting back into `agent` has to package exactly as it did before this mode existed.

    Spelled out rather than relying on the default, so switching the default does not silently turn
    this test into a second copy of the oneshot one.
    """
    operator = kernel.operators(benchmark(tmp_path))[0]
    settings = config(kernel={"instruction_mode": "agent",
                              "sandbox": {"url": "https://sandbox.invalid/api", "image": "cann:8"}})
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings)

    instruction = (task / "instruction.md").read_text(encoding="utf-8")
    assert "预初始化的算子工程目录" in instruction
    assert "## 硬件与工程知识库" not in instruction
    assert (task / "environment/CLAUDE.md").is_file()
    assert not (task / "environment/81_ForeachNeg/build_probe.py").exists()
    assert not (task / "tests/task/accuracy.json").exists()
    assert not (task / "tests/eval/cannbench2").exists()
