"""Tests for CANN Bench precision gate (`compare.py`), prepared case materialisation (`cases.py`),
and per-case isolated execution (`measure.py`).

The host running CI has no accelerator or PyTorch wheel installed, so a lightweight NumPy-free
pure-Python `torch` stand-in supplies exact IEEE-754 float32 / float16 / bfloat16 / integer /
boolean tensor semantics to exercise every branch of `compare.py`, `cases.py`, and `measure.py`.
"""
from __future__ import annotations

import importlib.util
import math
from pathlib import Path
import random
import struct
import sys
import types

import pytest

KERNEL_RESOURCES = Path(__file__).resolve().parents[1] / "src/trajevo/resources/kernel"


def _round_fp16(x: float) -> float:
    if math.isnan(x) or math.isinf(x):
        return x
    try:
        return struct.unpack("<e", struct.pack("<e", x))[0]
    except OverflowError:
        return math.copysign(float("inf"), x)


def _round_bf16(x: float) -> float:
    if math.isnan(x) or math.isinf(x):
        return x
    try:
        bits = struct.unpack("<I", struct.pack("<f", x))[0]
    except OverflowError:
        return math.copysign(float("inf"), x)
    # Round-to-nearest-even on top 16 bits
    rounding_bias = 0x7FFF + ((bits >> 16) & 1)
    bits = (bits + rounding_bias) & 0xFFFF0000
    return struct.unpack("<f", struct.pack("<I", bits))[0]


def _make_fake_torch() -> types.ModuleType:
    torch = types.ModuleType("torch")

    class Dtype:
        def __init__(self, name: str, floating: bool, elem_bytes: int, complex_: bool = False):
            self.name = name
            self.floating = floating
            self.elem_bytes = elem_bytes
            self.complex = complex_

        def __repr__(self) -> str:
            return f"torch.{self.name}"

    torch.float16 = Dtype("float16", True, 2)
    torch.bfloat16 = Dtype("bfloat16", True, 2)
    torch.float32 = Dtype("float32", True, 4)
    torch.float64 = Dtype("float64", True, 8)
    torch.int8 = Dtype("int8", False, 1)
    torch.uint8 = Dtype("uint8", False, 1)
    torch.int16 = Dtype("int16", False, 2)
    torch.int32 = Dtype("int32", False, 4)
    torch.int64 = Dtype("int64", False, 8)
    torch.bool = Dtype("bool", False, 1)
    torch.complex64 = Dtype("complex64", True, 8, complex_=True)

    class Device:
        def __init__(self, spec: str | "Device"):
            self.type = spec.type if isinstance(spec, Device) else str(spec).split(":")[0]

        def __repr__(self) -> str:
            return f"device(type={self.type!r})"

    torch.device = Device

    class Generator:
        def __init__(self, device: str = "cpu"):
            self.rng = random.Random(0)

        def manual_seed(self, seed: int) -> "Generator":
            self.rng = random.Random(int(seed))
            return self

    torch.Generator = Generator

    _global_rng = random.Random(0)

    def manual_seed(seed: int) -> None:
        _global_rng.seed(int(seed))

    torch.manual_seed = manual_seed

    def _cast_scalar(val, dtype: Dtype):
        if dtype == torch.bool:
            return bool(val)
        if not dtype.floating:
            return int(val)
        f = float(val)
        if dtype == torch.float16:
            return _round_fp16(f)
        if dtype == torch.bfloat16:
            return _round_bf16(f)
        return f

    class Tensor:
        def __init__(self, data: list, shape: tuple[int, ...], dtype: Dtype,
                     dev: str = "cpu", is_meta: bool = False):
            self._data = [_cast_scalar(v, dtype) for v in data]
            self.shape = tuple(shape)
            self.dtype = dtype
            self.device = Device(dev)
            self.is_meta = is_meta

        def numel(self) -> int:
            return math.prod(self.shape) if self.shape else 1

        def element_size(self) -> int:
            return self.dtype.elem_bytes

        def is_floating_point(self) -> bool:
            return self.dtype.floating and not self.dtype.complex

        def is_complex(self) -> bool:
            return self.dtype.complex

        def detach(self) -> "Tensor":
            return self

        def cpu(self) -> "Tensor":
            return self

        def contiguous(self) -> "Tensor":
            return self

        def is_contiguous(self) -> bool:
            return True

        def clone(self) -> "Tensor":
            return Tensor(list(self._data), self.shape, self.dtype, self.device.type, self.is_meta)

        def to(self, target) -> "Tensor":
            if isinstance(target, Dtype):
                return Tensor(self._data, self.shape, target, self.device.type, self.is_meta)
            dev = Device(target)
            return Tensor(list(self._data), self.shape, self.dtype, dev.type, self.is_meta)

        def reshape(self, *dims) -> "Tensor":
            if len(dims) == 1 and isinstance(dims[0], (tuple, list)):
                dims = tuple(dims[0])
            if dims == (-1,):
                return Tensor(self._data, (len(self._data),), self.dtype, self.device.type, self.is_meta)
            out = Tensor(self._data, dims, self.dtype, self.device.type, self.is_meta)
            out._data = self._data  # share backing buffer like reshape view when mutated in-place
            return out

        def view(self, target_dtype: Dtype) -> "Tensor":
            bits = []
            for v in self._data:
                if self.dtype == torch.float16:
                    raw = struct.unpack("<h", struct.pack("<e", v))[0]
                elif self.dtype == torch.bfloat16:
                    raw = struct.unpack("<i", struct.pack("<f", v))[0] >> 16
                elif self.dtype == torch.float32:
                    raw = struct.unpack("<i", struct.pack("<f", v))[0]
                else:
                    raw = struct.unpack("<q", struct.pack("<d", v))[0]
                bits.append(raw)
            return Tensor(bits, self.shape, target_dtype, self.device.type)

        def __getitem__(self, idx):
            if isinstance(idx, Tensor) and idx.dtype == torch.bool:
                picked = [v for v, m in zip(self._data, idx._data) if m]
                return Tensor(picked, (len(picked),), self.dtype, self.device.type)
            return self._data[idx]

        def __setitem__(self, idx: int, value) -> None:
            self._data[idx] = _cast_scalar(value, self.dtype)

        def _bin(self, other, op, out_dtype: Dtype | None = None) -> "Tensor":
            rhs = other._data if isinstance(other, Tensor) else [other] * len(self._data)
            dt = out_dtype or self.dtype
            return Tensor([op(a, b) for a, b in zip(self._data, rhs)], self.shape, dt, self.device.type)

        def __sub__(self, other):
            return self._bin(other, lambda a, b: a - b)

        def __add__(self, other):
            return self._bin(other, lambda a, b: a + b)

        def __mul__(self, other):
            return self._bin(other, lambda a, b: a * b)

        def __rmul__(self, other):
            return self.__mul__(other)

        def __truediv__(self, other):
            return self._bin(other, lambda a, b: a / b)

        def __lt__(self, other):
            return self._bin(other, lambda a, b: a < b, torch.bool)

        def __le__(self, other):
            return self._bin(other, lambda a, b: a <= b, torch.bool)

        def __gt__(self, other):
            return self._bin(other, lambda a, b: a > b, torch.bool)

        def __ge__(self, other):
            return self._bin(other, lambda a, b: a >= b, torch.bool)

        def __ne__(self, other):
            return self._bin(other, lambda a, b: a != b, torch.bool)

        def __and__(self, other):
            return self._bin(other, lambda a, b: bool(a) and bool(b), torch.bool)

        def __or__(self, other):
            return self._bin(other, lambda a, b: bool(a) or bool(b), torch.bool)

        def __invert__(self):
            return Tensor([not bool(v) for v in self._data], self.shape, torch.bool, self.device.type)

        def abs(self) -> "Tensor":
            return Tensor([abs(v) for v in self._data], self.shape, self.dtype, self.device.type)

        def sum(self) -> int | float:
            return sum(int(v) if self.dtype == torch.bool else v for v in self._data)

        def any(self) -> bool:
            return any(bool(v) for v in self._data)

        def mean(self) -> float:
            return sum(self._data) / len(self._data)

        def max(self) -> float | int:
            return max(self._data)

    torch.Tensor = Tensor

    def tensor(values, dtype: Dtype = torch.float32, device: str = "cpu", is_meta: bool = False) -> Tensor:
        if not isinstance(values, list):
            return Tensor([values], (), dtype, device, is_meta)
        if values and isinstance(values[0], list):
            flat = [x for row in values for x in row]
            return Tensor(flat, (len(values), len(values[0])), dtype, device, is_meta)
        return Tensor(values, (len(values),), dtype, device, is_meta)

    torch.tensor = tensor

    def full_like(t: Tensor, fill: float) -> Tensor:
        return Tensor([fill] * len(t._data), t.shape, t.dtype, t.device.type)

    torch.full_like = full_like
    torch.zeros_like = lambda t: full_like(t, 0.0)

    def rand(shape, generator: Generator | None = None, dtype: Dtype = torch.float32, device: str = "cpu") -> Tensor:
        rng = generator.rng if generator else _global_rng
        n = math.prod(shape) if shape else 1
        return Tensor([rng.random() for _ in range(n)], tuple(shape), dtype, device)

    torch.rand = rand

    def randn(shape, dtype: Dtype = torch.float32, device: str = "cpu") -> Tensor:
        n = math.prod(shape) if shape else 1
        return Tensor([_global_rng.gauss(0.0, 1.0) for _ in range(n)], tuple(shape), dtype, device)

    torch.randn = randn

    def where(cond: Tensor, x, y) -> Tensor:
        xs = x._data if isinstance(x, Tensor) else [x] * len(cond._data)
        ys = y._data if isinstance(y, Tensor) else [y] * len(cond._data)
        dt = x.dtype if isinstance(x, Tensor) else (y.dtype if isinstance(y, Tensor) else torch.float32)
        dev = x.device.type if isinstance(x, Tensor) else cond.device.type
        return Tensor([a if c else b for c, a, b in zip(cond._data, xs, ys)], cond.shape, dt, dev)

    torch.where = where
    torch.isnan = lambda t: Tensor([isinstance(v, float) and math.isnan(v) for v in t._data], t.shape, torch.bool, t.device.type)
    torch.isinf = lambda t: Tensor([isinstance(v, float) and math.isinf(v) for v in t._data], t.shape, torch.bool, t.device.type)
    torch.isfinite = lambda t: Tensor([not (isinstance(v, float) and (math.isnan(v) or math.isinf(v))) for v in t._data], t.shape, torch.bool, t.device.type)
    torch.sign = lambda t: Tensor([0.0 if v == 0 else math.copysign(1.0, v) for v in t._data], t.shape, torch.float32, t.device.type)
    torch.maximum = lambda a, b: Tensor([max(x, y) for x, y in zip(a._data, b._data)], a.shape, a.dtype, a.device.type) if isinstance(b, Tensor) else Tensor([max(x, b) for x in a._data], a.shape, a.dtype, a.device.type)

    def equal(a: Tensor, b: Tensor) -> bool:
        if a.shape != b.shape or a.dtype != b.dtype:
            return False
        for x, y in zip(a._data, b._data):
            if isinstance(x, float) and math.isnan(x) and isinstance(y, float) and math.isnan(y):
                continue
            if x != y:
                return False
        return True

    torch.equal = equal

    _grad_state = [True]

    class _GradContext:
        def __init__(self, enabled: bool):
            self.enabled = enabled
            self.previous = None

        def __enter__(self):
            self.previous = _grad_state[0]
            _grad_state[0] = self.enabled
            return self

        def __exit__(self, *exc):
            _grad_state[0] = self.previous
            return False

    torch.no_grad = lambda: _GradContext(False)
    torch.enable_grad = lambda: _GradContext(True)
    torch.is_grad_enabled = lambda: _grad_state[0]

    nn = types.ModuleType("torch.nn")

    class Module:
        def to(self, device):
            self._device = Device(device)
            return self

        def eval(self):
            return self

        def __call__(self, *args, **kwargs):
            return self.forward(*args, **kwargs)

    nn.Module = Module
    torch.nn = nn
    return torch


@pytest.fixture()
def kernel_modules(monkeypatch):
    fake_torch = _make_fake_torch()
    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "torch.nn", fake_torch.nn)
    monkeypatch.syspath_prepend(str(KERNEL_RESOURCES))

    loaded = {}
    for mod_name in ("compare", "cases", "measure"):
        sys.modules.pop(mod_name, None)
        spec = importlib.util.spec_from_file_location(mod_name, KERNEL_RESOURCES / f"{mod_name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        spec.loader.exec_module(module)
        loaded[mod_name] = module
    yield fake_torch, loaded["compare"], loaded["cases"], loaded["measure"]
    for mod_name in ("compare", "cases", "measure"):
        sys.modules.pop(mod_name, None)


def test_cann_bench_float_tolerances_check_both_mean_and_max(kernel_modules):
    torch, compare, _, _ = kernel_modules
    ref = torch.tensor([1.0] * 100, dtype=torch.float32)

    # Close everywhere: passes
    good = torch.tensor([1.0 + 1e-5] * 100, dtype=torch.float32)
    assert compare.compare(ref, good).passed

    # Mean error passes (< 2^-13 ≈ 1.22e-4), but a single spike exceeds 10 * tau (≈ 1.22e-3): rejected
    spiky_vals = [1.0] * 99 + [1.005]
    spiky = torch.tensor(spiky_vals, dtype=torch.float32)
    out = compare.compare(ref, spiky)
    assert not out.passed and "largest" in out.why

    # Both mean and largest exceed the dtype bounds across all elements: rejected
    drifted = torch.tensor([1.0 + 2e-3] * 100, dtype=torch.float32)
    out2 = compare.compare(ref, drifted)
    assert not out2.passed and "mean relative error" in out2.why


def test_empty_tensor_is_never_counted_as_passing_evidence(kernel_modules):
    torch, compare, _, _ = kernel_modules
    empty_ref = torch.Tensor([], (0, 8), torch.float16)
    empty_cand = torch.Tensor([], (0, 8), torch.float16)
    outcome = compare.compare(empty_ref, empty_cand)
    assert outcome.passed and not outcome.evidence

    wrong_shape = torch.Tensor([], (0, 4), torch.float16)
    bad = compare.compare(empty_ref, wrong_shape)
    assert not bad.passed


def test_nan_and_inf_positions_and_signs_must_agree(kernel_modules):
    torch, compare, _, _ = kernel_modules
    ref = torch.tensor([float("inf"), float("-inf"), float("nan"), 2.0], dtype=torch.float32)
    same = torch.tensor([float("inf"), float("-inf"), float("nan"), 2.0], dtype=torch.float32)
    assert compare.compare(ref, same).passed

    flipped_inf = torch.tensor([float("-inf"), float("-inf"), float("nan"), 2.0], dtype=torch.float32)
    assert not compare.compare(ref, flipped_inf).passed

    missing_nan = torch.tensor([float("inf"), float("-inf"), 0.0, 2.0], dtype=torch.float32)
    assert not compare.compare(ref, missing_nan).passed


def test_non_compute_requires_bit_exact_floats(kernel_modules):
    torch, compare, _, _ = kernel_modules
    ref = torch.tensor([1.0, 2.0, 3.0], dtype=torch.float32)
    tiny_diff = torch.tensor([1.0 + 1e-6, 2.0, 3.0], dtype=torch.float32)
    assert compare.compare(ref, tiny_diff, non_compute=False).passed
    assert not compare.compare(ref, tiny_diff, non_compute=True).passed
    assert compare.compare(ref, ref.clone(), non_compute=True).passed


def test_special_values_are_injected_at_head_and_tail_and_seeded_by_operator(kernel_modules):
    torch, _, cases, _ = kernel_modules
    base = [[torch.tensor([0.0] * 16, dtype=torch.float32)]]
    entries = [{"inputs": [{"name": "x", "type": "tensor", "dtype": "float32", "shape": [16]}],
                "trajevo_range": "special_values", "trajevo_note": "special"}]
    first = cases.wanted_cases(base, [], entries, "10_Relu")[0].inputs[0]
    second = cases.wanted_cases(base, [], entries, "10_Relu")[0].inputs[0]

    # Head and tail hold +inf, -inf, nan
    assert math.isinf(first[0]) and first[0] > 0
    assert math.isinf(first[1]) and first[1] < 0
    assert math.isnan(first[2])
    assert math.isnan(first[13])
    assert math.isinf(first[14]) and first[14] < 0
    assert math.isinf(first[15]) and first[15] > 0
    # Deterministic across calls for the same operator
    assert torch.equal(first, second)


def test_measure_isolates_each_case_and_rejects_empty_only_suites(tmp_path, kernel_modules, monkeypatch):
    _, _, _, measure = kernel_modules
    monkeypatch.setenv("TRAJEVO_DEVICE", "npu")

    # Reference crashes on case 0 (negative index simulation), empty on case 1, valid on case 2.
    (tmp_path / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if x.numel() == 1:\n"
        "            raise ValueError('invalid case precondition')\n"
        "        return x * 2.0\n"
        "def get_input_groups():\n"
        "    return [\n"
        "        [torch.tensor([1.0], dtype=torch.float32)],\n"
        "        [torch.Tensor([], (0,), torch.float32)],\n"
        "        [torch.tensor([1.0, 2.0, 3.0, 4.0], dtype=torch.float32)],\n"
        "    ]\n",
        encoding="utf-8",
    )
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        return x * 2.0\n",
        encoding="utf-8",
    )
    (tmp_path / "prepared_cases.json").write_text(
        '{"trajevo_range": "default"}\n' * 3,
        encoding="utf-8",
    )
    report = measure.judge(tmp_path, "10_Scale")
    assert report["passed"] is True
    assert len(report["dropped"]) == 1  # broken reference case dropped cleanly
    assert report["cases"] == 2         # empty + valid ran
    assert report["proved"] == 1        # only the non-empty case counted as evidence

    # Now test an operator whose cases ONLY produce empty tensors: must NOT pass!
    empty_dir = tmp_path / "empty_only"
    empty_dir.mkdir()
    (empty_dir / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x): return x\n"
        "def get_input_groups():\n"
        "    return [[torch.Tensor([], (0, 4), torch.float16)]]\n",
        encoding="utf-8",
    )
    (empty_dir / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x): return x\n",
        encoding="utf-8",
    )
    (empty_dir / "prepared_cases.json").write_text('{"trajevo_range": "default"}\n', encoding="utf-8")
    empty_report = measure.judge(empty_dir, "99_Empty")
    assert empty_report["passed"] is False
    assert empty_report["proved"] == 0


def test_measure_runs_reference_with_grad_and_candidate_without_grad(tmp_path, kernel_modules, monkeypatch):
    """Gradient references compute their golden via autograd inside forward() and must not be
    wrapped in no_grad; the candidate keeps the measured no_grad path."""
    _, _, _, measure = kernel_modules
    monkeypatch.setenv("TRAJEVO_DEVICE", "npu")

    (tmp_path / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if not torch.is_grad_enabled():\n"
        "            raise RuntimeError('reference requires grad')\n"
        "        return x * 2.0\n"
        "def get_input_groups():\n"
        "    return [[torch.tensor([1.0, 2.0, 3.0], dtype=torch.float32)]]\n",
        encoding="utf-8",
    )
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if torch.is_grad_enabled():\n"
        "            raise RuntimeError('candidate must run under no_grad')\n"
        "        return x * 2.0\n",
        encoding="utf-8",
    )
    (tmp_path / "prepared_cases.json").write_text('{"trajevo_range": "default"}\n', encoding="utf-8")
    report = measure.judge(tmp_path, "10_Grad")
    assert report["passed"] is True and report["failed"] == 0 and report["proved"] == 1


def test_measure_isolates_candidate_exception_per_case_and_checks_device(tmp_path, kernel_modules, monkeypatch):
    _, _, _, measure = kernel_modules
    monkeypatch.setenv("TRAJEVO_DEVICE", "npu")

    (tmp_path / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x): return x + 1.0\n"
        "def get_input_groups():\n"
        "    return [\n"
        "        [torch.tensor([1.0, 2.0], dtype=torch.float32)],\n"
        "        [torch.tensor([1.0, 2.0, 3.0], dtype=torch.float32)],\n"
        "    ]\n",
        encoding="utf-8",
    )
    # Candidate crashes on length-2 input, succeeds on length-3 input: case 1 must still execute!
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if x.numel() == 2:\n"
        "            raise RuntimeError('tiling crash on 2')\n"
        "        return x + 1.0\n",
        encoding="utf-8",
    )
    (tmp_path / "prepared_cases.json").write_text('{"trajevo_range": "default"}\n' * 2, encoding="utf-8")
    report = measure.judge(tmp_path, "10_AddOne")
    assert report["passed"] is False
    assert report["failed"] == 1 and report["proved"] == 1
    assert [r["status"] for r in report["results"]] == ["failed", "passed"]

    # Candidate moves output back to CPU instead of NPU: rejected as unmaterialised on accelerator.
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        return (x + 1.0).to('cpu')\n",
        encoding="utf-8",
    )
    cpu_report = measure.judge(tmp_path, "10_AddOne")
    assert cpu_report["passed"] is False
    assert any("expected 'npu'" in r["why"] for r in cpu_report["results"])


def test_skill_verify_runs_reference_with_grad_and_candidate_without_grad(
    tmp_path, kernel_modules, monkeypatch, capsys
):
    """The solver self-test must mirror the verifier: reference with autograd enabled for
    gradient operators, candidate under no_grad."""
    import json

    skill_script = (
        KERNEL_RESOURCES.parent
        / "skills/ascendc-testcase-design/scripts/verify_cannbench_precision.py"
    )
    spec = importlib.util.spec_from_file_location("verify_cannbench_precision_grad", skill_script)
    assert spec and spec.loader
    self_verify = importlib.util.module_from_spec(spec)
    sys.modules["verify_cannbench_precision_grad"] = self_verify
    spec.loader.exec_module(self_verify)
    (tmp_path / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if not torch.is_grad_enabled():\n"
        "            raise RuntimeError('reference requires grad')\n"
        "        return x * 2.0\n"
        "def get_input_groups():\n"
        "    return [[torch.tensor([1.0, 2.0, 3.0], dtype=torch.float32)]]\n",
        encoding="utf-8",
    )
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        if torch.is_grad_enabled():\n"
        "            raise RuntimeError('candidate must run under no_grad')\n"
        "        return x * 2.0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["verify_cannbench_precision.py", str(tmp_path), "--cpu"])
    assert self_verify.main() == 0
    report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert report["passed"] is True and report["proved"] == 1


def test_skill_verify_cannbench_precision_matches_strict_gate(tmp_path, kernel_modules, monkeypatch, capsys):
    """The solver self-test script (`ascendc-testcase-design/scripts/verify_cannbench_precision.py`)
    delegates to the verifier's measure.py/cases.py/compare.py, so its accuracy, range
    materialisation, trial-2 and evidence gate are identical to the hidden verifier."""
    import json

    skill_script = (
        KERNEL_RESOURCES.parent
        / "skills/ascendc-testcase-design/scripts/verify_cannbench_precision.py"
    )
    spec = importlib.util.spec_from_file_location("verify_cannbench_precision", skill_script)
    assert spec and spec.loader
    self_verify = importlib.util.module_from_spec(spec)
    sys.modules["verify_cannbench_precision"] = self_verify
    spec.loader.exec_module(self_verify)

    (tmp_path / "model.py").write_text(
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x): return x\n"
        "def get_input_groups():\n"
        "    return [[torch.tensor([1.0] * 100, dtype=torch.float32)]]\n",
        encoding="utf-8",
    )
    # 1) Valid close output passes
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x): return x + 1e-5\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["verify_cannbench_precision.py", str(tmp_path), "--cpu"])
    assert self_verify.main() == 0
    ok_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert ok_report["passed"] is True and ok_report["proved"] == 1

    # 2) Single-element outlier (which loose `matched_ratio >= 0.9` would pass!) is caught by MARE
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        vals = [1.0] * 99 + [1.02]\n"
        "        return torch.tensor(vals, dtype=torch.float32)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["verify_cannbench_precision.py", str(tmp_path), "--cpu"])
    assert self_verify.main() == 1
    fail_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert fail_report["passed"] is False
    assert "mean relative error" in fail_report["failures"][0] and "largest" in fail_report["failures"][0]

    # 3) Tensor subclass (FakeTensor / lazy wrapper) is rejected by strict `type(cand) is torch.Tensor`
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class FakeTensor(torch.Tensor):\n"
        "    pass\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        return FakeTensor(list(x._data), x.shape, x.dtype)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["verify_cannbench_precision.py", str(tmp_path), "--cpu"])
    assert self_verify.main() == 1
    fake_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert fake_report["passed"] is False and "must be exact torch.Tensor" in fake_report["failures"][0]

    # 4) `--two-trial` (+0.01 perturbation) catches a kernel that hardcodes/caches trial-1 output
    (tmp_path / "model_new_ascendc.py").write_text(
        "import torch, torch.nn as nn\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        return torch.tensor([1.0] * 100, dtype=torch.float32)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["verify_cannbench_precision.py", str(tmp_path), "--cpu", "--two-trial"])
    assert self_verify.main() == 1
    cached_report = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert cached_report["passed"] is False and cached_report["trials"] == 2
    assert any("trial-2" in msg for msg in cached_report["failures"])


def test_cannbench_small_value_and_cancellation_error_count_fallbacks(kernel_modules):
    """cann-bench aligned fallbacks: <=2 small-value or cancellation errors pass when the
    same-precision native baseline has none; >=3 fail."""
    torch, compare, _, _ = kernel_modules

    # Small-value region: |golden| < 2^-14 for fp32.
    base_small = torch.tensor([1e-5] * 500 + [1.0] * 500, dtype=torch.float32)
    cand2 = base_small.clone()
    cand2[0] = 1e-2
    cand2[1] = 1e-2
    assert compare.compare(base_small, cand2).passed
    cand3 = cand2.clone()
    cand3[2] = 1e-2
    assert not compare.compare(base_small, cand3).passed

    # Cancellation region: |golden| = 0.01 in fp16 cancellation band [2^-11, 2^-5),
    # output near zero (<2^-5).
    base_cancel = torch.tensor([0.01] * 100, dtype=torch.float16)
    cancel2 = base_cancel.clone()
    cancel2[0] = 0.0
    cancel2[1] = 0.0
    assert compare.compare(base_cancel, cancel2).passed
    cancel3 = cancel2.clone()
    cancel3[2] = 0.0
    assert not compare.compare(base_cancel, cancel3).passed


def test_cannbench_inf_saturation_and_contiguous_and_native_ratio(kernel_modules):
    torch, compare, _, _ = kernel_modules

    # One-sided Inf saturates to signed max finite and continues comparison.
    ref = torch.tensor([65504.0, 1.0], dtype=torch.float16)
    cand_inf = torch.tensor([float("inf"), 1.0], dtype=torch.float16)
    assert compare.compare(ref, cand_inf).passed
    assert compare.compare(cand_inf, ref).passed

    # NaN masks must still agree.
    ref_nan = torch.tensor([float("nan"), 1.0], dtype=torch.float32)
    cand_finite = torch.tensor([1.0, 1.0], dtype=torch.float32)
    assert not compare.compare(ref_nan, cand_finite).passed

    # Non-contiguous candidate output is rejected structurally.
    bad_layout = torch.tensor([1.0, 2.0], dtype=torch.float32)
    bad_layout.is_contiguous = lambda: False
    verdict = compare.compare_tensor(torch.tensor([1.0, 2.0], dtype=torch.float32),
                                     bad_layout, "out")
    assert not verdict.passed and "non-contiguous" in verdict.reason

    # Normal-region three-way ratio: candidate error / native error <= (5, 1.5).
    golden = torch.tensor([1.0] * 100, dtype=torch.float32)
    native = torch.tensor([1.02] * 100, dtype=torch.float32)
    assert compare.compare(golden, torch.tensor([1.03] * 100, dtype=torch.float32),
                           native=native).passed
    assert not compare.compare(golden, torch.tensor([1.04] * 100, dtype=torch.float32),
                               native=native).passed

    # hifloat32 threshold table aligned with cann-bench.
    assert compare.tolerance("hifloat32") == 2.0 ** -11
