from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from trajevo.production import kernel_skeleton

ASSETS = Path(__file__).resolve().parents[1] / "src/trajevo/resources"
VALIDATOR = ASSETS / "kernel/eval/validate_ascendc_impl.py"


def _stage(tmp_path: Path, op_name: str, model_src: str, case_row: dict | None = None) -> Path:
    ref = tmp_path / f"{op_name}.py"
    ref.write_text(model_src, encoding="utf-8")
    json_path = None
    if case_row is not None:
        json_path = tmp_path / f"{op_name}.json"
        json_path.write_text(json.dumps(case_row) + "\n", encoding="utf-8")
    target = tmp_path / "env" / op_name
    kernel_skeleton.stage_kernel_skeleton(target, op_name, ref, public_json=json_path)
    return target


def test_numeric_prefix_op_name_is_sanitized_and_passes_ast_validator(tmp_path):
    """Benchmark names like `10_Relu` start with digits; the generated Python/C++ symbol must be a
    valid identifier (`op_10_Relu`) and `model_new_ascendc.py` must pass `validate_ascendc_impl.py`."""
    src = """import torch
import torch.nn as nn

class Model(nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return torch.relu(x)
"""
    target = _stage(
        tmp_path,
        "10_Relu",
        src,
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [256]}]},
    )

    cmake = (target / "kernel/CMakeLists.txt").read_text(encoding="utf-8")
    setup_py = (target / "kernel/setup.py").read_text(encoding="utf-8")
    register_cpp = (target / "kernel/register.cpp").read_text(encoding="utf-8")
    ops_h = (target / "kernel/ops.h").read_text(encoding="utf-8")
    host_cpp = (target / "kernel/op_host/op_10_Relu.cpp").read_text(encoding="utf-8")
    kernel_cpp = (target / "kernel/op_kernel/op_10_Relu_kernel.cpp").read_text(encoding="utf-8")
    model_new = (target / "model_new_ascendc.py").read_text(encoding="utf-8")

    # Release default without FORCE, multi-file GLOB discovery, optional tiling_api & catlass hooks
    assert 'set(CMAKE_BUILD_TYPE "Release"' in cmake
    assert "FORCE" not in cmake
    assert 'file(GLOB KERNEL_SRCS CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/op_kernel/*.cpp")' in cmake
    assert 'file(GLOB HOST_SRCS CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/op_host/*.cpp")' in cmake
    assert "tiling_api" in cmake and "catlass/include" in cmake
    assert "OUTPUT_NAME op_10_Relu_ext" in cmake
    assert 'OP_NAME = "op_10_Relu"' in setup_py
    assert 'm.def("op_10_Relu(Tensor x) -> Tensor");' in register_cpp
    assert "TORCH_LIBRARY_IMPL(npu, PrivateUse1, m)" in register_cpp
    assert "at::Tensor op_10_Relu(const at::Tensor &x);" in ops_h
    assert "EXEC_KERNEL_CMD(op_10_Relu_kernel," in host_cpp
    # 1 input queue + 1 output queue, BUFFER_NUM=2 -> 4 buffers budgeted in tile sizing.
    assert "int64_t _bufferCoefficient = _dtypeSize * 4;" in host_cpp
    assert "class KernelOp10Relu" in kernel_cpp
    assert "torch.ops.npu.op_10_Relu(x)" in model_new
    assert "torch.ops.load_library" in model_new

    # Generated starter must pass AST fallback check right away
    res = subprocess.run(
        [sys.executable, str(VALIDATOR), str(target / "model_new_ascendc.py")],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_complex_multi_input_multi_output_optional_and_init_params(tmp_path):
    """Verify skeleton handles multi-tensor inputs, optional tensor/scalar args, init params,
    C++ keyword parameter names, and multi-tensor tuple returns (e.g. FlashAttention / Sort / Conv)."""
    src = """import torch
import torch.nn as nn

SCALE = 0.125

class Model(nn.Module):
    def __init__(self, eps: float = 1e-5, scale: float = SCALE):
        super().__init__()
        self.eps = eps
        self.scale = scale

    def forward(self, q: torch.Tensor, k: torch.Tensor, v: torch.Tensor, mask=None, causal: bool = False):
        return q, k

def get_init_inputs():
    return [1e-5, SCALE]
"""
    case = {
        "inputs": [
            {"name": "q", "type": "tensor", "required": True, "dtype": "bfloat16", "shape": [2, 8, 64, 64]},
            {"name": "k", "type": "tensor", "required": True, "dtype": "bfloat16", "shape": [2, 8, 64, 64]},
            {"name": "v", "type": "tensor", "required": True, "dtype": "bfloat16", "shape": [2, 8, 64, 64]},
            {"name": "mask", "type": "tensor", "required": False, "dtype": "float16", "shape": [64, 64]},
            {"name": "causal", "type": "bool", "value": False},
        ]
    }
    target = _stage(tmp_path, "flash_attn_fused", src, case)
    register_cpp = (target / "kernel/register.cpp").read_text(encoding="utf-8")
    ops_h = (target / "kernel/ops.h").read_text(encoding="utf-8")
    host_cpp = (target / "kernel/op_host/flash_attn_fused.cpp").read_text(encoding="utf-8")
    kernel_cpp = (target / "kernel/op_kernel/flash_attn_fused_kernel.cpp").read_text(encoding="utf-8")
    model_new = (target / "model_new_ascendc.py").read_text(encoding="utf-8")

    assert "-> (Tensor, Tensor)" in register_cpp
    assert "Tensor q, Tensor k, Tensor v, Tensor? mask" in register_cpp
    assert "std::tuple<at::Tensor, at::Tensor> flash_attn_fused(" in ops_h
    assert "const c10::optional<at::Tensor> &mask" in ops_h
    assert "int64_t _causal_l = causal ? 1 : 0;" in host_cpp
    assert "float _eps_l = static_cast<float>(eps);" in host_cpp
    assert "GM_ADDR in0, GM_ADDR in1" in kernel_cpp and "GM_ADDR in2" in kernel_cpp
    # 3 input queues + 1 output queue, BUFFER_NUM=2 -> 8 buffers budgeted in tile sizing.
    assert "int64_t _bufferCoefficient = _dtypeSize * 8;" in host_cpp
    assert "torch.ops.npu.flash_attn_fused(q, k, v, mask, causal, self.eps, self.scale)" in model_new

    res = subprocess.run(
        [sys.executable, str(VALIDATOR), str(target / "model_new_ascendc.py")],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_pure_scalar_op_uses_catchall_dispatch_key(tmp_path):
    """An operator with no tensor inputs has no PrivateUse1 dispatch key and must use CatchAll."""
    src = """import torch
import torch.nn as nn

class Model(nn.Module):
    def forward(self, start: int, end: int, step: int = 1):
        return torch.arange(start, end, step)
"""
    target = _stage(tmp_path, "99_Arange", src)
    register_cpp = (target / "kernel/register.cpp").read_text(encoding="utf-8")
    host_cpp = (target / "kernel/op_host/op_99_Arange.cpp").read_text(encoding="utf-8")
    assert "TORCH_LIBRARY_IMPL(npu, CatchAll, m)" in register_cpp
    assert "纯标量驱动算子" in host_cpp


def test_measure_detect_soc_version_prefers_ascendc_then_container_soc(monkeypatch):
    import importlib.util
    import types

    fake_cases = types.ModuleType("cases")
    fake_compare = types.ModuleType("compare")
    monkeypatch.setitem(sys.modules, "cases", fake_cases)
    monkeypatch.setitem(sys.modules, "compare", fake_compare)
    spec = importlib.util.spec_from_file_location("trajevo_measure_test", ASSETS / "kernel/measure.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.delenv("ASCENDC_SOC_VERSION", raising=False)
    monkeypatch.setenv("SOC_VERSION", "Ascend910B2C")
    assert mod._detect_soc_version() == "Ascend910B2C"

    monkeypatch.setenv("ASCENDC_SOC_VERSION", "Ascend910B4")
    assert mod._detect_soc_version() == "Ascend910B4"

    monkeypatch.delenv("ASCENDC_SOC_VERSION", raising=False)
    monkeypatch.delenv("SOC_VERSION", raising=False)
    assert mod._detect_soc_version() == "Ascend910B3"

