"""Tests for hardware-architecture pre-screening (`kernel_screen.py`) and the verifier's
`torch.compile` speedup gate (`measure.py` + `verify.py`)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import web

from trajevo.agents.deployment import ASSETS
from trajevo.core.config import ConfigError
from trajevo.production import kernel, kernel_screen
from conftest import config, run_at


def _make_benchmark(root: Path) -> Path:
    seed = root / "bench"
    seed.mkdir(parents=True, exist_ok=True)
    for name, body, dtype in (
        ("10_Relu", "def forward(self, x): return torch.relu(x)\n", "float16"),
        ("11_Fp8Matmul", "def forward(self, x, y): return torch._scaled_mm(x, y)\n", "float8_e4m3fn"),
        ("12_ViewOnly", "def forward(self, x): return x.reshape(-1)\n", "float16"),
    ):
        (seed / f"{name}.py").write_text(
            "import torch, torch.nn as nn\n"
            "class Model(nn.Module):\n"
            f"    {body}"
            "def get_input_groups(): return [[torch.ones(16, 16)]]\n"
            "def get_init_inputs(): return []\n",
            encoding="utf-8",
        )
        (seed / f"{name}.json").write_text(
            json.dumps({"inputs": [{"name": "x", "type": "tensor", "dtype": dtype, "shape": [16, 16]}]}) + "\n",
            encoding="utf-8",
        )
    return seed


def test_normalize_arch_and_load_spec_from_bundled_skills():
    assert kernel_screen.normalize_arch(None) == "A2"
    assert kernel_screen.normalize_arch("") == "A2"
    assert kernel_screen.normalize_arch("Ascend910B3") == "A2"
    assert kernel_screen.normalize_arch("ascend910_9372") == "A3"
    assert kernel_screen.normalize_arch("Ascend950DT") == "A5"

    spec = kernel_screen.load_arch_spec("A2", ASSETS)
    assert "Atlas A2" in spec
    assert "ops/npu-arch/SKILL.md" in spec
    assert "npu-hardware-params.md" in spec
    assert "DAV_2201" in spec


def test_package_writes_speedup_config_and_instruction(tmp_path):
    # `agent` is named explicitly: this test is about the speedup gate and the arch wording in
    # TrajEvo's own instruction, not about whichever mode is the default.
    settings_ = config(harbor={"approved_images": ["cann:8"]},
                       kernel={"target_arch": "A3", "min_speedup": 1.2})
    ops = kernel.operators(_make_benchmark(tmp_path))
    task = kernel.package(ops[0], tmp_path / "tasks", "cann:8", ASSETS, settings_, project_root=tmp_path)

    speedup_cfg = json.loads((task / "tests/task/speedup.json").read_text(encoding="utf-8"))
    assert speedup_cfg["min_speedup"] == 1.2
    assert speedup_cfg["baseline"] == "torch.compile"
    assert speedup_cfg["warmup"] == 30
    assert speedup_cfg["iters"] == 5

    meta = json.loads((task / "trajevo.json").read_text(encoding="utf-8"))
    assert meta["target_arch"] == "A3"
    assert meta["min_speedup"] == 1.2

    instr = (task / "instruction.md").read_text(encoding="utf-8")
    # The single-shot brief is the instruction now: it names the workspace and the probe, and it
    # does not leak the speedup gate.
    assert "10_Relu" in instr and "build_probe.py" in instr
    assert "torch.compile" not in instr
    assert "1.20x" not in instr


def test_speedup_ratio_is_adjustable_in_existing_run_without_fork(tmp_path):
    """Changing `kernel.min_speedup` (e.g. 1.2 -> 0.8 or 0.0) in an existing run must be accepted
    by `Store.check_config()` without forcing a new run, and `verify.py` must honour the live
    `TRAJEVO_MIN_SPEEDUP` override from `local.yaml`."""
    from conftest import run_at
    from trajevo.core.state import Store

    cfg_12 = config(harbor={"approved_images": ["cann:8"]}, kernel={"min_speedup": 1.2})
    store = run_at(tmp_path, cfg_12, directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 1, "source": "import"}], target=1)
    cfg_08 = config(harbor={"approved_images": ["cann:8"]}, kernel={"min_speedup": 0.8})
    cfg_00 = config(harbor={"approved_images": ["cann:8"]}, kernel={"min_speedup": 0.0})
    Store(store.root).check_config(cfg_08)
    Store(store.root).check_config(cfg_00)


@pytest.mark.skipif(sys.platform == "win32", reason="bash -n differs under Git Bash on Windows")
def test_evaluate_ascendc_sh_syntax_and_help():
    script = ASSETS / "kernel/eval/evaluate_ascendc.sh"
    assert script.is_file()
    syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert syntax.returncode == 0, syntax.stderr
    help_out = subprocess.run(["bash", str(script), "--help"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert help_out.returncode == 0
    assert "evaluate_ascendc.sh" in help_out.stdout and "--non-compute" in help_out.stdout


async def _start_mock_judge(handler):
    app = web.Application()
    app.router.add_post("/v1/messages", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


async def test_import_screens_with_agent_caches_and_filters(tmp_path, monkeypatch):
    calls: list[str] = []
    grades: list[str] = []

    async def judge_handler(request: web.Request):
        body = await request.json()
        user_text = body["messages"][-1]["content"]
        if "operator-difficulty-grading" in body["system"]:
            assert "校准锚点：CANN Bench Season2" in body["system"]
            assert "torch.relu(x)" in user_text and "float16[16, 16]" in user_text
            grades.append(user_text.splitlines()[0])
            reply = {
                "operator": "10_Relu", "level": "L1", "category": "Elementwise", "confidence": "high",
                "alternative_level": None, "matched_signatures": ["L1: unary pointwise activation"],
                "evidence": [{"source": "10_Relu.py:3", "fact": "torch.relu(x)"},
                             {"source": "10_Relu.json:inputs", "fact": "one float16 tensor"}],
                "label_conflict": "none", "boundary_notes": "Similar to exp, no reduction",
                "rationale": "Each element is processed independently.",
            }
            return web.json_response({"content": [{"type": "text", "text": json.dumps(reply)}]})
        calls.append(user_text)
        if "Name: 11_Fp8Matmul" in user_text:
            reply = {"keep": False, "category": "arch_unsupported", "reason": "Atlas A2 (DAV_2201) does not support FP8."}
        elif "Name: 12_ViewOnly" in user_text:
            reply = {"keep": False, "category": "no_kernel_value", "reason": "Pure reshape has no device compute."}
        else:
            reply = {"keep": True, "category": "ok", "reason": "Standard FP16 ReLU supported on A2."}
        return web.json_response({"content": [{"type": "text", "text": json.dumps(reply)}], "stop_reason": "end_turn"})

    runner, url = await _start_mock_judge(judge_handler)
    try:
        settings_ = config(
            endpoints={"main": {"upstream": url, "api_key": "k"}},
            harbor={"approved_images": ["cann:8"]},
            kernel={"target_arch": "A2", "min_speedup": 1.2},
        )
        store = run_at(tmp_path, settings_, directions=[
            {"id": "ops", "title": "ops", "brief": "ops", "count": 3, "source": "import"}], target=3)
        handed = []

        async def submit(self, direction, task, environment=None, assignment=None):
            handed.append(task.name)
            return {"status": "accepted", "key": f"rev-{task.name}", "direction": direction,
                    "attempts": [{"passed": True}]}

        monkeypatch.setattr("trajevo.production.submit.Submission.submit", submit)
        bench = _make_benchmark(tmp_path)

        # First call: screen-only does not submit anything and populates cache.
        dry = await kernel.import_tasks(store, settings_, "ops", bench, screen_only=True)
        assert dry["screen_only"] is True
        assert dry["target_arch"] == "A2"
        assert [item["operator"] for item in dry["kept"]] == ["10_Relu"]
        assert {item["operator"]: item["category"] for item in dry["filtered"]} == {
            "11_Fp8Matmul": "arch_unsupported",
            "12_ViewOnly": "no_kernel_value",
        }
        assert handed == []
        assert len(calls) == 3 and not grades

        # Only the retained operator is graded, after reusing the architecture verdicts.
        res = await kernel.import_tasks(store, settings_, "ops", bench, "cann:8")
        assert len(calls) == 3
        assert grades == ["operator: 10_Relu"]
        assert handed == ["10_Relu"]
        assert res["imported"] == 1
        assert len(res["filtered"]) == 2
        assert all(item["cached"] for item in res["filtered"])
        assert res["tasks"][0]["level"] == "L1" and res["tasks"][0]["level_source"] == "skill"
        task = store.workspace("ops") / "tasks/10_Relu"
        assert kernel.imported(task)["level"] == "L1"
        assert (task / "tests/task/level").read_text().strip() == "L1"
        assert "level=L1, op=10_Relu" in (task / "instruction.md").read_text(encoding="utf-8")
        saved = tmp_path / ".trajevo/kernel_level/10_Relu.json"
        assert len(json.loads(saved.read_text(encoding="utf-8"))["evidence"]) == 2

        # Skipping architecture screening does not bypass grading. Same content hits the cache.
        async def repeat():
            result = await kernel.import_tasks(store, settings_, "ops", bench, "cann:8",
                                               only=["10_Relu"], skip_screen=True)
            return result["tasks"][0]

        assert (await repeat())["level"] == "L1"
        assert len(grades) == 1
        with (bench / "10_Relu.py").open("a", encoding="utf-8") as f:
            f.write("# updated reference\n")
        assert (await repeat())["level"] == "L1"
        assert len(grades) == 2
        (bench / "levels.json").write_text('{"10_Relu": "level2"}', encoding="utf-8")
        declared = await repeat()
        assert declared["level"] == "L2" and declared["level_source"] == "levels_file"
        assert len(grades) == 2
    finally:
        await runner.cleanup()


async def test_screen_failure_raises_config_error(tmp_path):
    async def broken_handler(request: web.Request):
        return web.json_response({"content": [{"type": "text", "text": "not valid json"}]}, status=200)

    runner, url = await _start_mock_judge(broken_handler)
    try:
        settings_ = config(
            endpoints={"main": {"upstream": url, "api_key": "k"}},
            harbor={"approved_images": ["cann:8"]},
        )
        store = run_at(tmp_path, settings_, directions=[
            {"id": "ops", "title": "ops", "brief": "ops", "count": 1, "source": "import"}], target=1)
        with pytest.raises(ConfigError, match="hardware architecture screening failed"):
            await kernel.import_tasks(store, settings_, "ops", _make_benchmark(tmp_path), "cann:8",
                                      only=["10_Relu"], screen_only=True)
    finally:
        await runner.cleanup()


def _make_fake_measure_env(tmp_path: Path, speedup_cfg: dict | None, fake_measure_body: str):
    """Assemble a minimal verifier workspace that invokes real `verify.py` with a stubbed
    `measure.py` and passing `validate_ascendc_impl.py`."""
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir(parents=True)
    (eval_dir / "validate_ascendc_impl.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")

    task_dir = tmp_path / "task"
    task_dir.mkdir()
    (task_dir / "model.py").write_text("class Model: pass\n", encoding="utf-8")
    (task_dir / "10_Relu.json").write_text("{}\n", encoding="utf-8")
    (task_dir / "operator").write_text("10_Relu\n", encoding="utf-8")
    (task_dir / "type").write_text("compute\n", encoding="utf-8")
    if speedup_cfg is not None:
        (task_dir / "speedup.json").write_text(json.dumps(speedup_cfg), encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    (artifacts / "kernel").mkdir(parents=True)
    (artifacts / "model_new_ascendc.py").write_text("class ModelNew: pass\n", encoding="utf-8")
    (artifacts / "kernel/op.cpp").write_text("// stub\n", encoding="utf-8")

    measure_script = tmp_path / "measure_stub.py"
    measure_script.write_text(fake_measure_body, encoding="utf-8")

    reward = tmp_path / "logs/reward.json"
    env = {
        **os.environ,
        "TRAJEVO_REWARD": str(reward),
        "TRAJEVO_ARTIFACTS": str(artifacts),
        "TRAJEVO_TASK": str(task_dir),
        "TRAJEVO_EVAL": str(eval_dir),
        "TRAJEVO_MEASURE": str(measure_script),
        "TRAJEVO_WORK": str(tmp_path / "work"),
    }
    return env, reward


def test_verify_passes_and_fails_on_speedup_gate(tmp_path):
    # Case 1: speedup 1.5x > 1.2x -> reward 1
    stub_pass = """\
import json, os
assert os.environ.get("TRAJEVO_MIN_SPEEDUP") == "1.2"
print(json.dumps({
    "compiled": True, "passed": True, "correctness_passed": True,
    "cases": 4, "proved": 4, "failed": 0, "results": [],
    "performance": {
        "enabled": True, "baseline": "torch.compile", "threshold": 1.2,
        "passed": True, "geomean_speedup": 1.5, "cases_timed": 4, "cases_total": 4, "why": ""
    }
}))
"""
    env, reward = _make_fake_measure_env(tmp_path / "pass", {"min_speedup": 1.2, "warmup": 3, "iters": 10}, stub_pass)
    done = subprocess.run([sys.executable, str(ASSETS / "kernel/verify.py")], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert done.returncode == 0
    assert json.loads(reward.read_text(encoding="utf-8"))["task_completed_correctly"] == 1
    details = json.loads(reward.with_name("reward-details.json").read_text(encoding="utf-8"))
    assert details["performance"]["geomean_speedup"] == 1.5

    # Case 2: correctness ok, speedup 1.05x <= 1.2x -> reward 0
    stub_slow = """\
import json
print(json.dumps({
    "compiled": True, "passed": False, "correctness_passed": True,
    "cases": 4, "proved": 4, "failed": 0, "results": [],
    "why": "geomean speedup over torch.compile is 1.050x across 4 normal cases (required > 1.200x)",
    "performance": {
        "enabled": True, "baseline": "torch.compile", "threshold": 1.2,
        "passed": False, "geomean_speedup": 1.05, "cases_timed": 4, "cases_total": 4,
        "why": "geomean speedup over torch.compile is 1.050x across 4 normal cases (required > 1.200x)"
    }
}))
"""
    env2, reward2 = _make_fake_measure_env(tmp_path / "slow", {"min_speedup": 1.2}, stub_slow)
    done2 = subprocess.run([sys.executable, str(ASSETS / "kernel/verify.py")], env=env2, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert done2.returncode == 0
    assert json.loads(reward2.read_text(encoding="utf-8"))["task_completed_correctly"] == 0
    details2 = json.loads(reward2.with_name("reward-details.json").read_text(encoding="utf-8"))
    assert "1.050x" in details2["reason"]

    # Case 3: torch.compile baseline unavailable -> measure exits 2 -> verify exits 2 without writing reward
    stub_infra = """\
import json, sys
print(json.dumps({"compiled": True, "usable": False, "why": "torch.compile baseline unavailable on all 4 normal cases"}))
sys.exit(2)
"""
    env3, reward3 = _make_fake_measure_env(tmp_path / "infra", {"min_speedup": 1.2}, stub_infra)
    done3 = subprocess.run([sys.executable, str(ASSETS / "kernel/verify.py")], env=env3, capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert done3.returncode == 2
    assert not reward3.exists()
    assert "torch.compile baseline unavailable" in done3.stderr


def test_measure_benchmark_speedup_logic_unit():
    """Directly exercise `measure.benchmark_speedup` (normal-case filtering, geomean math,
    pass/fail threshold, and exit-2 `Unusable` when `torch.compile` fails on every case)."""
    import importlib.util
    import types
    from dataclasses import dataclass

    fake_torch = types.ModuleType("torch")

    class FakeTensor:
        def __init__(self, values, floating=True):
            self._values = list(values)
            self._floating = floating

        def is_floating_point(self):
            return self._floating

        def numel(self):
            return len(self._values)

        def clone(self):
            return FakeTensor(self._values, self._floating)

        def to(self, dev):
            return self

    class _AllBox:
        def __init__(self, ok):
            self._ok = ok

        def all(self):
            return self._ok

    import math as _math
    fake_torch.Tensor = FakeTensor
    fake_torch.isfinite = lambda t: _AllBox(all(_math.isfinite(v) for v in t._values))
    fake_torch.float16 = "fp16"
    fake_torch.bfloat16 = "bf16"
    fake_torch.float32 = "fp32"
    fake_torch.float64 = "fp64"
    fake_torch.device = lambda name: types.SimpleNamespace(type=name)

    @dataclass
    class FakeCase:
        index: int
        inputs: list
        init_inputs: list
        origin: str

    class FakeModel:
        def to(self, dev):
            return self

        def eval(self):
            return self

        def __call__(self, x):
            return x

    saved_torch = sys.modules.get("torch")
    saved_cases = sys.modules.get("cases")
    saved_compare = sys.modules.get("compare")
    sys.modules["torch"] = fake_torch
    try:
        sys.path.insert(0, str(ASSETS / "kernel"))
        spec = importlib.util.spec_from_file_location("kernel_measure_unit", ASSETS / "kernel/measure.py")
        assert spec is not None and spec.loader is not None
        kernel_measure = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(kernel_measure)

        normal1 = FakeCase(index=0, inputs=[FakeTensor([1.0, 2.0])], init_inputs=[], origin="default")
        normal2 = FakeCase(index=1, inputs=[FakeTensor([3.0, 4.0])], init_inputs=[], origin="symmetric_medium")
        special = FakeCase(index=2, inputs=[FakeTensor([float("nan"), 1.0])], init_inputs=[], origin="special_values")
        boundary = FakeCase(index=3, inputs=[FakeTensor([65504.0])], init_inputs=[], origin="type_boundary")

        kernel_measure._compile_reference = lambda m, d: m
        # 2x faster on normal1 (2.0ms vs 1.0ms) and 1.5x faster on normal2 (3.0ms vs 2.0ms) -> geomean sqrt(3) ≈ 1.732x
        timings = iter([2.0, 1.0, 3.0, 2.0])
        kernel_measure._time_callable_ms = lambda fn, mk, dev, w, it: next(timings)

        perf = kernel_measure.benchmark_speedup(
            FakeModel, FakeModel, [normal1, normal2, special, boundary],
            fake_torch.device("cpu"), min_speedup=1.2, warmup=1, iters=2,
        )
        assert perf["passed"] is True
        assert perf["cases_total"] == 2  # special_values and type_boundary excluded
        assert perf["cases_timed"] == 2
        assert abs(perf["geomean_speedup"] - (3.0 ** 0.5)) < 1e-3

        # 1.1x speedup -> fails > 1.2x gate
        timings_slow = iter([1.1, 1.0, 1.1, 1.0])
        kernel_measure._time_callable_ms = lambda fn, mk, dev, w, it: next(timings_slow)
        perf_slow = kernel_measure.benchmark_speedup(
            FakeModel, FakeModel, [normal1, normal2],
            fake_torch.device("cpu"), min_speedup=1.2, warmup=1, iters=2,
        )
        assert perf_slow["passed"] is False
        assert "1.100x" in perf_slow["why"]

        # torch.compile fails on every case -> raises Unusable (verifier exits 2)
        def broken_compile(m, d):
            raise RuntimeError("backend unsupported")

        kernel_measure._compile_reference = broken_compile
        with pytest.raises(kernel_measure.Unusable, match="torch.compile baseline unavailable"):
            kernel_measure.benchmark_speedup(
                FakeModel, FakeModel, [normal1, normal2],
                fake_torch.device("cpu"), min_speedup=1.2, warmup=1, iters=2,
            )
    finally:
        if saved_torch is None:
            sys.modules.pop("torch", None)
        else:
            sys.modules["torch"] = saved_torch
        if saved_cases is None:
            sys.modules.pop("cases", None)
        else:
            sys.modules["cases"] = saved_cases
        if saved_compare is None:
            sys.modules.pop("compare", None)
        else:
            sys.modules["compare"] = saved_compare


def test_prepared_suite_capped_at_30_preserving_public_ranges_and_primes(tmp_path):
    """Combined public + private suite must not exceed `kernel.max_cases` (default 30), while
    keeping every public case (balanced across CANN Bench v2's 7 purpose categories, C1+C2),
    large-shape throughput cases, the 7 CANN Bench value ranges, and prime unaligned cases."""
    from trajevo.production import kernel_cases

    # Build 40 distinct seed rows covering all 7 purpose categories:
    # distinct dtypes (float16, float32), distinct ranks (1D/2D/3D), distinct attributes,
    # unaligned tail shapes, small boundary, and a large throughput shape.
    seed_rows = [
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [8]}, {"name": "dim", "type": "int", "value": 0}]},  # boundary
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [256]}, {"name": "dim", "type": "int", "value": 0}]},  # hotspot
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [131]}, {"name": "dim", "type": "int", "value": 0}]},  # tail (unaligned)
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float32", "shape": [128]}, {"name": "dim", "type": "int", "value": 0}]},  # dtype
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [4, 64]}, {"name": "dim", "type": "int", "value": 0}]},  # shape (2D)
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [4, 64]}, {"name": "dim", "type": "int", "value": 1}]},  # attribute
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [1024, 1024]}, {"name": "dim", "type": "int", "value": 0}]},  # throughput (1M)
    ]
    for i in range(33):
        dtype = "float16" if i % 2 == 0 else "float32"
        rank = (i % 3) + 1
        shape = [128 + i * 4] if rank == 1 else ([4, 64 + i * 4] if rank == 2 else [2, 4, 32 + i * 4])
        seed_rows.append({"inputs": [{"name": "x", "type": "tensor", "dtype": dtype, "shape": shape},
                                     {"name": "dim", "type": "int", "value": 0}]})

    public_rows = kernel_cases.select_public_rows(seed_rows)
    suite = kernel_cases.construct_suite_rows(seed_rows, public_rows=public_rows)
    assert len(public_rows) == 7
    assert len(suite) == 30

    # Public subset covers distinct dtypes, ranks, attributes, unaligned tail, boundary, and throughput,
    # while keeping local cases lightweight (reserving the heaviest 1M stress case for private when others exist).
    pub_dtypes = {r["inputs"][0]["dtype"] for r in public_rows}
    pub_ranks = {len(r["inputs"][0]["shape"]) for r in public_rows}
    pub_dims = {r["inputs"][1]["value"] for r in public_rows}
    assert {"float16", "float32"} <= pub_dtypes
    assert len(pub_ranks) >= 2
    assert {0, 1} <= pub_dims
    assert any(kernel_cases._is_unaligned_512b(r) for r in public_rows)
    assert any(kernel_cases._primary_numel(r) <= 16 for r in public_rows)

    # Every public case is contained in the capped suite.
    suite_keys = {kernel_cases._dedup_key(r, r["trajevo_range"]) for r in suite}
    for pub in public_rows:
        assert kernel_cases._dedup_key(pub, "default") in suite_keys

    # Largest throughput stress case ([1024, 1024]) is guaranteed in the capped suite (C1).
    assert any(r["inputs"][0]["shape"] == [1024, 1024] for r in suite)
    assert all("trajevo_purpose" in r for r in suite)

    # All 7 CANN Bench value ranges are preserved.
    ranges = {r["trajevo_range"] for r in suite}
    assert set(kernel_cases.VALUE_RANGES).issubset(ranges)

    # Prime unaligned cases are present.
    assert any(str(r.get("trajevo_note", "")).startswith("prime unaligned") for r in suite)

    # Also verify end-to-end through `prepare_operator_cases`.
    ref = tmp_path / "10_BigOp.py"
    cases_file = tmp_path / "10_BigOp.json"
    ref.write_text("import torch, torch.nn as nn\nclass Model(nn.Module):\n    def forward(self, x, dim=0): return x\n", encoding="utf-8")
    cases_file.write_text("".join(json.dumps(r) + "\n" for r in seed_rows), encoding="utf-8")
    suite_dir, manifest = kernel_cases.prepare_operator_cases(tmp_path, "10_BigOp", ref, cases_file)
    assert manifest["prepared_cases"] == 30
    assert manifest["public_cases"] == 30
    assert manifest["private_cases"] == 0
    assert manifest["private_case_ratio"] == 0.0
    assert "purposes" in manifest and "throughput" in manifest["purposes"]
    assert len((suite_dir / "prepared_cases.json").read_text(encoding="utf-8").splitlines()) == 30
    assert (suite_dir / "public_cases.json").read_text(encoding="utf-8") == (
        suite_dir / "prepared_cases.json"
    ).read_text(encoding="utf-8")

    # The private-split setting remains functional when configured above 0%.
    split_dir, split_manifest = kernel_cases.prepare_operator_cases(
        tmp_path / "split", "10_BigOp", ref, cases_file, private_ratio=0.2
    )
    assert split_manifest["private_cases"] > 0
    assert split_manifest["public_cases"] + split_manifest["private_cases"] == split_manifest["prepared_cases"]
    split_public = [json.loads(l) for l in (split_dir / "public_cases.json").read_text(encoding="utf-8").splitlines() if l.strip()]
    assert 0 < len(split_public) < split_manifest["prepared_cases"]


def test_grouped_msprof_csv_parser_and_skills_sync(tmp_path):
    """Verify bundled `skills.tar.gz` carries AscendOpGenSFT's performance analyzer + TrajEvo-backed
    `evaluate_ascendc.sh` and `measure._parse_grouped_msprof_csv` accurately splits one task_time
    CSV by EVENT_RECORD pairs."""
    import importlib.util
    import tarfile
    import types

    # 1. Bundled skills.tar.gz carries ascendc-performance-analyzer and TrajEvo evaluate_ascendc.sh
    with tarfile.open(ASSETS / "kernel/cannbot/skills.tar.gz", "r:gz") as tf:
        perf_py = tf.extractfile("skills/ascendc-performance-analyzer/script/performance.py").read().decode("utf-8")
        eval_sh = tf.extractfile("skills/ascendc-translator/scripts/evaluate_ascendc.sh").read().decode("utf-8")
        for name in ("verify_cannbench_precision.py", "measure.py", "cases.py", "compare.py",
                     "evaluate_accuracy.sh"):
            assert tf.extractfile(f"skills/ascendc-translator/scripts/{name}") is not None
        held_measure = tf.extractfile("skills/ascendc-translator/scripts/measure.py").read()
        held_verify = tf.extractfile("skills/ascendc-translator/scripts/verify_cannbench_precision.py").read()
        held_accuracy = tf.extractfile("skills/ascendc-translator/scripts/evaluate_accuracy.sh").read()
    assert "WARMUP_DEFAULT" in perf_py
    assert "verify_cannbench_precision.py" in eval_sh
    assert held_measure == (ASSETS / "kernel/measure.py").read_bytes()
    assert held_verify == (
        ASSETS / "skills/ascendc-testcase-design/scripts/verify_cannbench_precision.py"
    ).read_bytes()
    assert held_accuracy == (ASSETS / "kernel/eval/evaluate_ascendc.sh").read_bytes()

    # 2. Grouped CSV parser splits two cases x two impls (4 blocks = 8 EVENT_RECORD markers)
    fake_torch = types.ModuleType("torch")
    fake_torch.Tensor = type("FakeTensor", (), {})
    fake_torch.float16 = "fp16"
    fake_torch.bfloat16 = "bf16"
    fake_torch.float32 = "fp32"
    fake_torch.float64 = "fp64"
    saved_torch = sys.modules.get("torch")
    saved_cases = sys.modules.get("cases")
    saved_compare = sys.modules.get("compare")
    sys.modules["torch"] = fake_torch
    try:
        sys.path.insert(0, str(ASSETS / "kernel"))
        spec = importlib.util.spec_from_file_location("kernel_measure_msprof", ASSETS / "kernel/measure.py")
        assert spec is not None and spec.loader is not None
        kernel_measure = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(kernel_measure)

        prof_dir = tmp_path / "PROF_0001"
        out_dir = prof_dir / "mindstudio_profiler_output"
        out_dir.mkdir(parents=True)
        (out_dir / "task_time_0.csv").write_text(
            "kernel_type,kernel_name,task_start(us),task_time(us)\n"
            # warmup kernels before first marker should be ignored
            "AI_VECTOR_CORE,warmup_op,10,99.0\n"
            "EVENT_RECORD,ev0,20,0\n"
            "AI_VECTOR_CORE,ref_op,30,40.0\n"
            "EVENT_RECORD,ev1,80,0\n"
            "AI_VECTOR_CORE,warmup_cand,90,88.0\n"
            "EVENT_RECORD,ev2,100,0\n"
            "AI_VECTOR_CORE,cand_op,110,20.0\n"
            "EVENT_RECORD,ev3,140,0\n",
            encoding="utf-8",
        )
        manifest = tmp_path / "grouped_manifest.json"
        manifest.write_text(json.dumps({
            "blocks": [
                {"case": 0, "impl": "reference", "ok": True, "has_markers": True, "error": None},
                {"case": 0, "impl": "candidate", "ok": True, "has_markers": True, "error": None},
            ]
        }), encoding="utf-8")

        parsed, err = kernel_measure._parse_grouped_msprof_csv(prof_dir, manifest, repeats=1)
        assert err is None
        assert parsed is not None
        assert parsed[(0, "reference")]["duration_us"] == 40.0
        assert parsed[(0, "candidate")]["duration_us"] == 20.0

        # 3. Per-iteration marker pairs (CANN Bench v2 P1 median across 3 iterations) + zero-task anti-cheat (S2)
        (out_dir / "task_time_0.csv").write_text(
            "kernel_type,kernel_name,task_start(us),task_time(us)\n"
            "EVENT_RECORD,r0,10,0\nAI_VECTOR_CORE,ref_op,11,100.0\nEVENT_RECORD,r1,12,0\n"
            "EVENT_RECORD,r2,20,0\nAI_VECTOR_CORE,ref_op,21,40.0\nEVENT_RECORD,r3,22,0\n"
            "EVENT_RECORD,r4,30,0\nAI_VECTOR_CORE,ref_op,31,42.0\nEVENT_RECORD,r5,32,0\n"
            # Candidate with NO NPU kernels (CPU fallback / empty kernel) -> must be rejected with zeroed_by_no_npu_perf
            "EVENT_RECORD,c0,40,0\nEVENT_RECORD,c1,42,0\n",
            encoding="utf-8",
        )
        manifest.write_text(json.dumps({
            "blocks": [
                {"case": 0, "impl": "reference", "ok": True, "has_markers": True, "marker_pairs": 3, "error": None},
                {"case": 0, "impl": "candidate", "ok": True, "has_markers": True, "marker_pairs": 1, "error": None},
            ]
        }), encoding="utf-8")
        parsed2, err2 = kernel_measure._parse_grouped_msprof_csv(prof_dir, manifest, repeats=3)
        assert err2 is None and parsed2 is not None
        # Median of [100.0, 40.0, 42.0] = 42.0 (outlier 100.0 rejected)
        assert parsed2[(0, "reference")]["duration_us"] == 42.0
        assert parsed2[(0, "candidate")]["duration_us"] is None
        assert "zeroed_by_no_npu_perf" in str(parsed2[(0, "candidate")]["error"])

        # 4. Generated grouped wrapper allocates input clone pool OUTSIDE EVENT_RECORD markers and pins torch.npu APIs
        wrapper_src = kernel_measure._build_grouped_msprof_wrapper(
            tmp_path, [{"case": 0, "impl": "candidate", "case_path": "c.pt"}], manifest,
            warmup=30, repeats=5, seed=0,
        )
        assert "inputs_pool" in wrapper_src
        assert "_REAL_EVENT = torch.npu.Event" in wrapper_src
        assert "anti_cheat: candidate monkey-patched" in wrapper_src
        # No `_clone` call inside the timed loop between start_ev.record() and end_ev.record()
        timed_section = wrapper_src.split("start_ev.record()")[1].split("end_ev.record()")[0]
        assert "_clone(" not in timed_section
    finally:
        if saved_torch is None:
            sys.modules.pop("torch", None)
        else:
            sys.modules["torch"] = saved_torch
        if saved_cases is None:
            sys.modules.pop("cases", None)
        else:
            sys.modules["cases"] = saved_cases
        if saved_compare is None:
            sys.modules.pop("compare", None)
        else:
            sys.modules["compare"] = saved_compare


def test_cannbench2_compare_fp8_strict_dtype_and_small_value_guard():
    """Verify CANN Bench v2 A1 (strict torch.Tensor + strict dtype), A2 (FP8 E4M3/E5M2 tolerances
    and packed FP4 exact byte check), and zero-cost small-value guard in `compare.py`."""
    import importlib.util
    import math as _math
    import types

    fake_torch = types.ModuleType("torch")

    class FakeTensor:
        def __init__(self, values, dtype="fp16", shape=None):
            self._values = list(values)
            self.dtype = dtype
            self.shape = tuple(shape) if shape is not None else (len(self._values),)

        def numel(self):
            return len(self._values)

        def detach(self):
            return self

        def cpu(self):
            return self

        def is_contiguous(self):
            return True

        def contiguous(self):
            return self

        def view(self, dt):
            return FakeTensor(self._values, dtype=dt, shape=self.shape)

        def is_floating_point(self):
            return self.dtype in ("fp16", "bf16", "fp32", "fp64", "fp8_e4m3", "fp8_e5m2")

        def is_complex(self):
            return False

        def to(self, dt):
            return FakeTensor(self._values, dtype=dt, shape=self.shape)

        def __getitem__(self, mask):
            if isinstance(mask, FakeTensor):
                return FakeTensor([v for v, m in zip(self._values, mask._values) if m], dtype=self.dtype)
            return self

        def __sub__(self, other):
            if isinstance(other, (int, float)):
                return FakeTensor([a - other for a in self._values], dtype=self.dtype)
            return FakeTensor([a - b for a, b in zip(self._values, other._values)], dtype=self.dtype)

        def __mul__(self, other):
            if isinstance(other, (int, float)):
                return FakeTensor([a * other for a in self._values], dtype=self.dtype)
            return FakeTensor([a * b for a, b in zip(self._values, other._values)], dtype=self.dtype)

        def __add__(self, other):
            if isinstance(other, (int, float)):
                return FakeTensor([a + other for a in self._values], dtype=self.dtype)
            return FakeTensor([a + b for a, b in zip(self._values, other._values)], dtype=self.dtype)

        def __truediv__(self, other):
            return FakeTensor([a / b for a, b in zip(self._values, other._values)], dtype=self.dtype)

        def __lt__(self, other):
            return FakeTensor([a < other for a in self._values], dtype="bool")

        def __le__(self, other):
            return FakeTensor([a <= other for a in self._values], dtype="bool")

        def __gt__(self, other):
            return FakeTensor([a > other for a in self._values], dtype="bool")

        def __ge__(self, other):
            return FakeTensor([a >= other for a in self._values], dtype="bool")

        def __ne__(self, other):
            return FakeTensor([a != b for a, b in zip(self._values, other._values)], dtype="bool")

        def __and__(self, other):
            return FakeTensor([bool(a and b) for a, b in zip(self._values, other._values)], dtype="bool")

        def __or__(self, other):
            return FakeTensor([bool(a or b) for a, b in zip(self._values, other._values)], dtype="bool")

        def __invert__(self):
            return FakeTensor([not bool(a) for a in self._values], dtype="bool")

        def abs(self):
            return FakeTensor([abs(v) for v in self._values], dtype=self.dtype)

        def sum(self):
            return sum(1 if isinstance(v, bool) and v else (0 if isinstance(v, bool) else v) for v in self._values)

        def any(self):
            return any(bool(v) for v in self._values)

        def mean(self):
            return sum(self._values) / max(len(self._values), 1)

        def max(self):
            return max(self._values)

    class SubclassTensor(FakeTensor):
        pass

    fake_torch.Tensor = FakeTensor
    fake_torch.float16 = "fp16"
    fake_torch.bfloat16 = "bf16"
    fake_torch.float32 = "fp32"
    fake_torch.float64 = "fp64"
    fake_torch.float8_e4m3fn = "fp8_e4m3"
    fake_torch.float8_e5m2 = "fp8_e5m2"
    fake_torch.float4_e2m1fn_x2 = "fp4_x2"
    fake_torch.uint8 = "uint8"
    fake_torch.bool = "bool"
    fake_torch.isnan = lambda t: FakeTensor([_math.isnan(v) for v in t._values], dtype="bool")
    fake_torch.isinf = lambda t: FakeTensor([_math.isinf(v) for v in t._values], dtype="bool")
    fake_torch.isfinite = lambda t: FakeTensor([_math.isfinite(v) for v in t._values], dtype="bool")
    fake_torch.sign = lambda t: FakeTensor([0.0 if v == 0 else _math.copysign(1.0, v) for v in t._values], dtype=t.dtype)
    fake_torch.maximum = lambda a, b: FakeTensor([max(x, y) for x, y in zip(a._values, b._values)], dtype=a.dtype) if isinstance(b, FakeTensor) else FakeTensor([max(x, b) for x in a._values], dtype=a.dtype)
    fake_torch.equal = lambda a, b: a.dtype == b.dtype and a.shape == b.shape and a._values == b._values
    fake_torch.zeros_like = lambda t: FakeTensor([0.0] * len(t._values), dtype=t.dtype)
    fake_torch.where = lambda cond, a, b: FakeTensor(
        [va if c else vb for c, va, vb in zip(cond._values, a._values, b._values)], dtype=a.dtype
    )

    saved_torch = sys.modules.get("torch")
    sys.modules["torch"] = fake_torch
    try:
        spec = importlib.util.spec_from_file_location("kernel_compare_v2", ASSETS / "kernel/compare.py")
        assert spec is not None and spec.loader is not None
        comp = importlib.util.module_from_spec(spec)
        sys.modules["kernel_compare_v2"] = comp
        spec.loader.exec_module(comp)

        # A1: strict dtype & strict torch.Tensor identity
        v_dtype = comp.compare_tensor(FakeTensor([1.0], "fp16"), FakeTensor([1.0], "fp32"), "out")
        assert not v_dtype.passed and "strict dtype contract" in v_dtype.reason
        v_sub = comp.compare_tensor(FakeTensor([1.0], "fp16"), SubclassTensor([1.0], "fp16"), "out")
        assert not v_sub.passed and "exact torch.Tensor" in v_sub.reason

        # A2: FP8 E4M3 tolerance = 2^-3 = 0.125 -> 0.05 relative error passes; 0.2 fails
        assert comp.tolerance("fp8_e4m3") == 2.0 ** -3
        assert comp.tolerance("fp8_e5m2") == 2.0 ** -2
        fp8_ref = FakeTensor([1.0, 2.0], "fp8_e4m3")
        assert comp.compare_tensor(fp8_ref, FakeTensor([1.05, 2.1], "fp8_e4m3"), "out", native=fp8_ref).passed
        assert not comp.compare_tensor(fp8_ref, FakeTensor([1.2, 2.4], "fp8_e4m3"), "out", native=fp8_ref).passed

        # A2: packed FP4 verified as exact uint8 bytes
        assert comp.compare_tensor(FakeTensor([0x12, 0x34], "fp4_x2"), FakeTensor([0x12, 0x34], "fp4_x2"), "out").passed
        v_fp4_bad = comp.compare_tensor(FakeTensor([0x12, 0x34], "fp4_x2"), FakeTensor([0x12, 0x35], "fp4_x2"), "out")
        assert not v_fp4_bad.passed and "packed FP4 bytes" in v_fp4_bad.reason

        # Zero-cost small-value guard: |ref|=1e-5 < 2^-11 and |diff|=1e-5 <= 2^-16 passes without spurious MARE failure
        v_small = comp.compare_tensor(FakeTensor([1e-5, 1.0], "fp16"), FakeTensor([2e-5, 1.0], "fp16"), "out")
        assert v_small.passed
    finally:
        if saved_torch is None:
            sys.modules.pop("torch", None)
        else:
            sys.modules["torch"] = saved_torch


def test_dag_extraction_and_similarity_distinguishes_equivalent_vs_distinct_ops():
    """Static PyTorch DAG extraction normalizes equivalent APIs (`F.relu` == `torch.relu` ==
    `nn.ReLU`), distinguishes distinct ops (`relu` vs `sigmoid`), and distinguishes reordered
    fusions (`silu(a) * b` vs `silu(a * b)`)."""
    from trajevo.production import kernel_dag

    src_relu_f = (
        "import torch, torch.nn as nn, torch.nn.functional as F\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x): return F.relu(x)\n"
    )
    src_relu_nn = (
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.act = nn.ReLU()\n"
        "    def forward(self, x): return self.act(x.contiguous())\n"
    )
    src_sigmoid = (
        "import torch, torch.nn as nn\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x): return torch.sigmoid(x)\n"
    )
    src_swiglu_1 = (
        "import torch, torch.nn as nn, torch.nn.functional as F\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x):\n"
        "        a, b = torch.chunk(x, 2, dim=-1)\n"
        "        return F.silu(a) * b\n"
    )
    src_swiglu_reordered = (
        "import torch, torch.nn as nn, torch.nn.functional as F\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x):\n"
        "        a, b = torch.chunk(x, 2, dim=-1)\n"
        "        return F.silu(a * b)\n"
    )

    d_relu_f = kernel_dag.extract_dag(src_relu_f)
    d_relu_nn = kernel_dag.extract_dag(src_relu_nn)
    d_sig = kernel_dag.extract_dag(src_sigmoid)
    d_sw1 = kernel_dag.extract_dag(src_swiglu_1)
    d_sw2 = kernel_dag.extract_dag(src_swiglu_reordered)

    assert kernel_dag.dag_similarity(d_relu_f, d_relu_nn) == 1.0
    assert d_relu_f.signature == d_relu_nn.signature
    assert kernel_dag.dag_similarity(d_relu_f, d_sig) == 0.0
    # Reordered fusion shares the same ops (chunk, silu, mul) but different edge topology -> well below 0.85
    assert kernel_dag.dag_similarity(d_sw1, d_sw2) < 0.5


async def test_dag_dedup_runs_before_llm_screening_and_skips_duplicate_llm_calls(tmp_path):
    """Duplicate PyTorch operators are deduplicated locally via DAG similarity BEFORE the LLM
    screening stage, so the judge model is only called once per distinct computation graph."""
    seed = tmp_path / "dup_bench"
    seed.mkdir()
    specs = (
        ("1_ReluA", "def forward(self, x): return F.relu(x)\n"),
        ("2_ReluB", "def forward(self, x): return torch.relu(x.contiguous())\n"),
        ("3_ReluC", "def __init__(self):\n        super().__init__()\n        self.r = nn.ReLU()\n    def forward(self, x): return self.r(x)\n"),
        ("4_Sigmoid", "def forward(self, x): return torch.sigmoid(x)\n"),
    )
    for name, body in specs:
        (seed / f"{name}.py").write_text(
            "import torch, torch.nn as nn, torch.nn.functional as F\n"
            "class Model(nn.Module):\n"
            f"    {body}"
            "def get_input_groups(): return [[torch.ones(16)]]\n",
            encoding="utf-8",
        )
        (seed / f"{name}.json").write_text(
            json.dumps({"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [16]}]}) + "\n",
            encoding="utf-8",
        )

    llm_called_for: list[str] = []

    async def judge_handler(request: web.Request):
        body = await request.json()
        text = body["messages"][-1]["content"]
        for name, _ in specs:
            if f"Name: {name}" in text:
                llm_called_for.append(name)
                break
        reply = {"keep": True, "category": "ok", "reason": "Supported on A2."}
        return web.json_response({"content": [{"type": "text", "text": json.dumps(reply)}], "stop_reason": "end_turn"})

    runner, url = await _start_mock_judge(judge_handler)
    try:
        settings_ = config(
            endpoints={"main": {"upstream": url, "api_key": "k"}},
            harbor={"approved_images": ["cann:8"]},
            kernel={"target_arch": "A2", "dag_dedup_enabled": True, "dag_similarity_threshold": 0.85},
        )
        store = run_at(tmp_path, settings_, directions=[
            {"id": "ops", "title": "ops", "brief": "ops", "count": 4, "source": "import"}], target=4)

        res = await kernel.import_tasks(store, settings_, "ops", seed, screen_only=True)
        # Only 2 unique DAG representatives reached the LLM (1_ReluA and 4_Sigmoid);
        # 2_ReluB and 3_ReluC were dropped locally as `dag_duplicate` with 0 LLM calls.
        assert llm_called_for == ["1_ReluA", "4_Sigmoid"]
        assert [item["operator"] for item in res["kept"]] == ["1_ReluA", "4_Sigmoid"]
        dups = [item for item in res["filtered"] if item["category"] == "dag_duplicate"]
        assert [d["operator"] for d in dups] == ["2_ReluB", "3_ReluC"]
        assert all(d["duplicate_of"] == "1_ReluA" and d["similarity"] == 1.0 for d in dups)
    finally:
        await runner.cleanup()


async def test_dag_dedup_persists_across_import_batches_runs_and_single_op_imports(tmp_path, monkeypatch):
    """Cross-batch & cross-run DAG deduplication:
    1. Batch 1 imports `10_Relu` (`F.relu(x)`) -> persisted in `<project>/.trajevo/kernel_dag/index.json`.
    2. Batch 2 imports a single operator `97_relu` (`torch.relu(x.contiguous())`) from another
       benchmark directory (or another run in the same project) -> filtered out before packaging/
       submission even when `len(picked) == 1` and `skip_screen=True`.
    3. Re-importing the exact same operator `10_Relu` (retry) is NOT self-blocked.
    4. Even if `index.json` is missing (legacy run), `load_known_dags` backfills from already
       imported tasks under `runs/*/evidence/tasks/` or `runs/*/work/*/tasks/`."""
    from trajevo.production import kernel_dag
    from trajevo.production.submit import Submission

    batch1 = tmp_path / "bench_a"
    batch2 = tmp_path / "bench_b"
    batch1.mkdir()
    batch2.mkdir()

    def _write_op(root: Path, name: str, body: str) -> None:
        (root / f"{name}.py").write_text(
            "import torch, torch.nn as nn, torch.nn.functional as F\n"
            "class Model(nn.Module):\n"
            f"    {body}\n"
            "def get_input_groups(): return [[torch.ones(16)]]\n",
            encoding="utf-8",
        )
        (root / f"{name}.json").write_text(
            json.dumps({"level": "L1", "inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [16]}]}) + "\n",
            encoding="utf-8",
        )

    _write_op(batch1, "10_Relu", "def forward(self, x): return F.relu(x)")
    _write_op(batch2, "97_relu", "def forward(self, x): return torch.relu(x.contiguous())")
    _write_op(batch2, "11_Sigmoid", "def forward(self, x): return torch.sigmoid(x)")

    settings_ = config(
        harbor={"approved_images": ["cann:8"]},
        kernel={
            "target_arch": "A2",
            "screen_enabled": False,
            "dag_dedup_enabled": True,
            "dag_similarity_threshold": 0.85,
        },
    )
    store1 = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 5, "source": "import"}], target=5)

    submitted: list[str] = []

    async def fake_submit(self, direction: str, task: Path, *args, **kwargs):
        submitted.append(task.name)
        return {"status": "accepted", "key": f"rev-{task.name}"}

    monkeypatch.setattr(Submission, "submit", fake_submit)

    # Batch 1: imports 10_Relu and records its DAG in project index
    r1 = await kernel.import_tasks(store1, settings_, "ops", batch1, image="cann:8", skip_screen=True)
    assert r1["imported"] == 1
    assert submitted == ["10_Relu"]
    idx_file = kernel_dag.index_path(tmp_path)
    assert idx_file.is_file()
    assert "10_Relu" in json.loads(idx_file.read_text(encoding="utf-8"))["entries"]

    # Batch 2 (single duplicate op `only=["97_relu"]`): must be skipped even with len(picked) == 1
    r2 = await kernel.import_tasks(store1, settings_, "ops", batch2, image="cann:8",
                                   only=["97_relu"], skip_screen=True)
    assert r2["imported"] == 0
    assert submitted == ["10_Relu"]
    assert r2["filtered"][0]["operator"] == "97_relu"
    assert r2["filtered"][0]["category"] == "dag_duplicate"
    assert r2["filtered"][0]["duplicate_of"] == "10_Relu"

    # Batch 2 (all ops in bench_b): 97_relu skipped, 11_Sigmoid imported
    r3 = await kernel.import_tasks(store1, settings_, "ops", batch2, image="cann:8", skip_screen=True)
    assert r3["imported"] == 1
    assert [t["operator"] for t in r3["tasks"]] == ["11_Sigmoid"]
    assert submitted == ["10_Relu", "11_Sigmoid"]

    # Retrying the exact same operator `10_Relu` is allowed (not self-blocked)
    r_retry = await kernel.import_tasks(store1, settings_, "ops", batch1, image="cann:8",
                                        only=["10_Relu"], skip_screen=True)
    assert r_retry["imported"] == 1
    assert submitted == ["10_Relu", "11_Sigmoid", "10_Relu"]

    # Cross-run + legacy backfill: remove index.json and start a second run in the same project;
    # existing packaged task in store1 (`runs/run/work/ops/tasks/10_Relu`) must still block `97_relu`.
    idx_file.unlink()
    store2 = run_at(tmp_path, settings_, name="run2", directions=[
        {"id": "ops", "title": "ops", "brief": "ops", "count": 5, "source": "import"}], target=5)
    r_cross = await kernel.import_tasks(store2, settings_, "ops", batch2, image="cann:8",
                                        only=["97_relu"], skip_screen=True)
    assert r_cross["imported"] == 0
    assert r_cross["filtered"][0]["duplicate_of"] == "10_Relu"
    assert idx_file.is_file()  # backfilled automatically





