from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tomllib
import types

import pytest

from conftest import config, run_at

from trajevo.core.config import ConfigError
from trajevo.evaluation.harbor import validate_task
from trajevo.production import kernel, kernel_cases

ASSETS = Path(__file__).resolve().parents[1] / "src/trajevo/resources"


def settings(image: str = "cann:8", **extra):
    """A configuration whose environments come from `image`, started by a provider."""
    return config(harbor={"approved_images": [image]},
                  kernel={"sandbox": {"url": "https://sandbox.invalid/api", "image": image}, **extra})


REFERENCE = '''import torch
import torch.nn as nn
import torch.nn.functional as F
import json
import os


class Model(nn.Module):
    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return F.relu(x)


def get_input_groups():
    json_path = os.path.join(os.path.dirname(__file__), "10_Relu.json")
    with open(json_path, "r") as f:
        cases = [json.loads(line) for line in f if line.strip()]
    return [[torch.randn(c["inputs"][0]["shape"])] for c in cases]


def get_init_inputs():
    return []
'''
CASES = '{"inputs": [{"name": "x", "type": "tensor", "required": true, "dtype": "float16", "shape": [256]}]}\n'


def benchmark(tmp_path: Path, names=("10_Relu", "11_Sigmoid", "3_LogicalNot")) -> Path:
    """A seed directory shaped like the benchmark's: a reference and its cases, side by side."""
    directory = tmp_path / "level0"
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / f"{name}.py").write_text(REFERENCE.replace("10_Relu", name), encoding="utf-8")
        (directory / f"{name}.json").write_text(CASES, encoding="utf-8")
        (directory / f"{name}_all_case.json").write_text(CASES * 50, encoding="utf-8")
    return directory


def test_a_problem_is_a_reference_with_its_cases_beside_it(tmp_path):
    found = kernel.operators(benchmark(tmp_path))
    assert [o.name for o in found] == ["10_Relu", "11_Sigmoid", "3_LogicalNot"]
    assert all(o.cases.name.endswith(".json") and "_all_case" not in o.cases.name for o in found)


def test_files_without_a_pair_are_not_problems(tmp_path):
    directory = benchmark(tmp_path, names=("10_Relu",))
    (directory / "helper.py").write_text("# not a problem\n", encoding="utf-8")
    (directory / "99_NoCases.py").write_text("# no cases beside it\n", encoding="utf-8")
    assert [o.name for o in kernel.operators(directory)] == ["10_Relu"]
    with pytest.raises(ConfigError, match="holds no operator problems"):
        kernel.operators(tmp_path / "empty" if (tmp_path / "empty").mkdir() is None else tmp_path)


def test_a_package_is_a_native_harbor_task(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    data = tomllib.loads((task / "task.toml").read_text())
    assert data["schema_version"] == "1.4"
    assert data["verifier"]["environment_mode"] == "separate"
    assert (task / "instruction.md").is_file() and (task / "tests/test.sh").is_file()
    assert not (task / "solution").exists()
    assert data["environment"]["docker_image"] == "cann:8"
    assert data["verifier"]["environment"]["docker_image"] == "cann:8"
    assert not list(task.rglob("Dockerfile"))


def test_the_agent_receives_public_subset_only_while_verifier_holds_private_suite(tmp_path):
    """Public/private split: the agent gets `model.py` plus a small public subset (<=5 clean seed
    rows) so it sees the exact input contract without guessing, while the verifier holds the full
    public + hidden private CANN Bench suite (`prepared_cases.json`)."""
    directory = tmp_path / "level0"
    directory.mkdir()
    (directory / "10_Relu.py").write_text(REFERENCE, encoding="utf-8")
    seed_lines = [
        json.dumps({"inputs": [{"name": "x", "type": "tensor", "dtype": dt, "shape": [4 * (i + 1), 256]}]})
        for i, dt in enumerate(["float16", "bfloat16", "float32", "float16", "bfloat16", "float32", "float16", "float32"])
    ]
    (directory / "10_Relu.json").write_text("\n".join(seed_lines) + "\n", encoding="utf-8")
    operator = kernel.operators(directory)[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())

    # Agent workspace gets only the small public subset (<= 5 seed rows, zero private prime/range rows)
    public_rows = [
        json.loads(line)
        for line in (task / "environment/10_Relu.json").read_text().splitlines()
        if line.strip()
    ]
    assert 1 <= len(public_rows) <= kernel_cases.PUBLIC_CASE_LIMIT
    assert all("trajevo_range" not in r for r in public_rows)
    assert not (task / "environment/prepared_cases.json").exists()
    assert (task / "environment/model.json").is_file()
    agent_model = (task / "environment/model.py").read_text()
    assert "class Model" in agent_model and "def get_input_groups" in agent_model
    assert (task / "environment/CLAUDE.md").is_file()
    assert not (task / "environment/.claude").exists()
    assert not (task / "environment/.cannbot").exists()
    assert not (task / "environment/10_Relu").exists()

    # Verifier workspace holds the full public + hidden private prepared suite and judging scripts.
    verifier_model = (task / "tests/task/model.py").read_text()
    assert "def get_input_groups" in verifier_model
    prepared_rows = [
        json.loads(line)
        for line in (task / "tests/task/prepared_cases.json").read_text().splitlines()
        if line.strip()
    ]
    assert len(prepared_rows) > len(public_rows)
    assert {"default", "symmetric_small", "type_boundary", "special_values"} <= {
        r["trajevo_range"] for r in prepared_rows
    }
    assert (task / "tests/task/operator").read_text().strip() == "10_Relu"
    for script in ("verify.py", "measure.py", "cases.py", "compare.py"):
        assert (task / "tests" / script).is_file()


def test_chunk_operator_prime_expansion_preserves_even_chunk_axis(tmp_path):
    """Regression: for `chunk(2, dim=dim)` operators like SwiGLU, synthesised unaligned shapes must
    keep the chunked axis even (e.g. 1022, 4, 38) while remaining non-512B-aligned, rather than
    producing odd sizes like `3` (which accidentally broadcasts `2` vs `1`) or `1009` (which crashes
    reference `chunk(2)`)."""
    swiglu_ref = (
        "import torch\n"
        "import torch.nn as nn\n"
        "import torch.nn.functional as F\n"
        "class Model(nn.Module):\n"
        "    def forward(self, x, dim=-1):\n"
        "        x1, x2 = torch.chunk(x, 2, dim=dim)\n"
        "        return F.silu(x1) * x2\n"
    )
    seed_rows = [
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [4, 256]},
                    {"name": "dim", "type": "int", "value": 0}]},
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [4, 8, 16, 256]},
                    {"name": "dim", "type": "int", "value": 0}]},
        {"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [16, 512]},
                    {"name": "dim", "type": "int", "value": -1}]},
    ]
    rows = kernel_cases.construct_suite_rows(seed_rows, reference_source=swiglu_ref)
    for row in rows:
        shape = row["inputs"][0]["shape"]
        dim = row["inputs"][1]["value"]
        assert shape[dim] % 2 == 0, f"chunk axis dim={dim} must be even in {shape}"
    # Still contains non-512B-aligned rows (e.g. innermost 1021/1022/1537)
    assert any(kernel_cases._is_unaligned_512b(r) for r in rows)


def test_prepared_cases_follow_cann_bench_and_bind_to_operator_for_reuse(tmp_path):
    """Test cases are constructed once at task-preparation time (prime unaligned shapes + CANN
    Bench value distributions) and bound to the operator in `.trajevo/kernel_cases/<op>/` so
    subsequent imports reuse the exact same suite without regenerating."""
    project = tmp_path / "project"
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    first_task = kernel.package(operator, tmp_path / "tasks1", "cann:8", ASSETS, settings(), project_root=project)

    bound_dir = project / ".trajevo/kernel_cases/10_Relu"
    assert (bound_dir / "manifest.json").is_file()
    manifest_before = json.loads((bound_dir / "manifest.json").read_text())
    rows = [json.loads(line) for line in (bound_dir / "prepared_cases.json").read_text().splitlines() if line.strip()]

    # Seed had 1 aligned [256] float16 case (512B). Preparation must add prime unaligned shapes
    # (1009, 4097, ...) and all CANN Bench value ranges including the three mandatory ones.
    ranges = {r["trajevo_range"] for r in rows}
    assert {"default", "symmetric_small", "type_boundary", "special_values"} <= ranges
    shapes = [tuple(r["inputs"][0]["shape"]) for r in rows]
    assert any(dim in kernel_cases.PRIME_DIMS for sh in shapes for dim in sh)

    # Sentinel edit on disk proves a second `package()` reuses the bound suite instead of rebuilding.
    sentinel_marker = bound_dir / "prepared_cases.json"
    mtime_before = sentinel_marker.stat().st_mtime_ns
    second_task = kernel.package(operator, tmp_path / "tasks2", "cann:8", ASSETS, settings(), project_root=project)
    assert sentinel_marker.stat().st_mtime_ns == mtime_before
    assert (first_task / "tests/task/prepared_cases.json").read_text() == (
        second_task / "tests/task/prepared_cases.json"
    ).read_text()
    assert json.loads((bound_dir / "manifest.json").read_text()) == manifest_before


def test_only_sources_are_collected_never_the_agents_build(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    data = tomllib.loads((task / "task.toml").read_text())
    kernel_artifact = [a for a in data["artifacts"] if isinstance(a, dict)][0]
    assert kernel_artifact["source"] == "kernel"
    assert "build" in kernel_artifact["exclude"] and "dist" in kernel_artifact["exclude"]


def test_instruction_and_cannbot_sync_dataset_distillation_with_public_private_split(tmp_path):
    """Verify AscendOpGenSFT single-session alignment:
    - `CLAUDE.md` is the AscendOpGenSFT `ascend-kernel-developer` system prompt directly in the
      main session (no subagent dispatch, no hooks, no case-simplifier / Phase 2 / Phase 6).
    - `instruction.md` is short and does not describe verifier strictness, precision formulas, or
      speedup gates (preventing the agent from micro-aligning with torch quirks).
    - `skills.tar.gz` bundles the 10 AscendOpGenSFT skills (excluding `ascendc-case-simplifier`)
      with `ascendc-translator/scripts/evaluate_ascendc.sh` backed by TrajEvo's verification script.
    - Producer (`出题`) sessions still carry `ascendc-testcase-design`."""
    import re
    import subprocess
    import tarfile

    from trajevo.agents.deployment import ADOPT_SKILLS, BUILD_SKILLS, DERIVE_SKILLS, SALVAGE_SKILLS

    # 1) Producer (`出题`) sessions still carry `ascendc-testcase-design`
    for session_skills in (BUILD_SKILLS, DERIVE_SKILLS, ADOPT_SKILLS, SALVAGE_SKILLS):
        assert "ascendc-testcase-design" in session_skills
    producer_skill = ASSETS / "skills/ascendc-testcase-design"
    assert (producer_skill / "SKILL.md").is_file()
    assert (producer_skill / "scripts/coverage_check.py").is_file()
    assert (producer_skill / "scripts/expand_cannbench_cases.py").is_file()
    assert (producer_skill / "scripts/verify_cannbench_precision.py").is_file()

    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    told = (task / "instruction.md").read_text()
    claude_md = (task / "environment/CLAUDE.md").read_text()

    # Short instruction aligned with AscendOpGenSFT: no precision formulas, no speedup gates,
    # no subagent instructions.
    assert "生成ascendC算子，npu=0，算子描述文件为 model.py，输出到 10_Relu/" in told
    assert len(told.splitlines()) <= 5
    for leak in ("torch.compile", "min_speedup", "bit for bit", "2^-10", "2^-13", "隐藏私有集", "verify_local.sh", "hook"):
        assert leak not in told, f"instruction.md must not mention {leak!r}"

    # Single-session CLAUDE.md aligned with AscendOpGenSFT ascend-kernel-developer:
    assert "# Ascend Kernel Developer" in claude_md
    assert "ascendc-design-doc-generator" in claude_md
    assert "ascendc-code-gen" in claude_md
    assert "ascendc-tilelang-designer" in claude_md
    assert "ascendc-translator" in claude_md
    assert "ascendc-performance-analyzer" in claude_md
    assert "ascendc-precision-debug" in claude_md
    assert "ascendc-precision-tuning" in claude_md
    assert "ascendc-trace-recorder" in claude_md
    assert ".claude/skills/ascendc-translator/scripts/evaluate_ascendc.sh" in claude_md

    # No hooks, no case-simplifier / Phase 2 / Phase 6, no .json.bak, no ops-lab/,
    # and no verifier-strictness / speedup-gate descriptions.
    forbidden = re.compile(
        r"Hook\s*机制|skill_script_hook|toolUse\s*hook|测试用例精简|Case\s*精简|case-simplifier|"
        r"##\s*Phase\s*2:|##\s*Phase\s*6:|全量用例验证|\.json\.bak|ops-lab/|"
        r"verify_cannbench|min_speedup|torch\.compile"
    )
    for label, text in (("instruction.md", told), ("CLAUDE.md", claude_md)):
        match = forbidden.search(text)
        assert match is None, f"{label} contains forbidden text: {match.group(0)!r}"

    # Verify bundled `skills.tar.gz` holds the 10 AscendOpGenSFT skills (no case-simplifier),
    # archive_tasks, and TrajEvo's verification-backed evaluate_ascendc.sh.
    bundle = ASSETS / "kernel/cannbot/skills.tar.gz"
    assert bundle.is_file()
    with tarfile.open(bundle, "r:gz") as archive:
        names = set(archive.getnames())
        eval_sh = archive.extractfile("skills/ascendc-translator/scripts/evaluate_ascendc.sh").read().decode("utf-8")
        bundled_validate = archive.extractfile("skills/ascendc-translator/scripts/validate_ascendc_impl.py").read()
        # Extract both AST validator scripts to verify runtime import compatibility
        extract_root = tmp_path / "extracted_skills"
        archive.extract("skills/ascendc-translator/scripts/validate_ascendc_impl.py", extract_root)
        archive.extract("skills/ascendc-tilelang-designer/scripts/validate_tilelang_impl.py", extract_root)
    assert not any("case-simplifier" in n for n in names)
    for expected_skill in (
        "ascendc-code-gen",
        "ascendc-design-doc-generator",
        "ascendc-operator-project-init",
        "ascendc-performance-analyzer",
        "ascendc-precision-debug",
        "ascendc-precision-tuning",
        "ascendc-tilelang-designer",
        "ascendc-trace-recorder",
        "ascendc-translator",
        "npu-arch",
    ):
        assert f"skills/{expected_skill}/SKILL.md" in names, f"missing skill {expected_skill}"
    assert "skills/ascendc-translator/scripts/verify_cannbench_precision.py" in names
    assert "verify_cannbench_precision.py" in eval_sh
    assert "archive_tasks/_kernel_setup_common.py" in names
    # Byte-for-byte parity between agent-side and verifier-side AST validator
    assert bundled_validate == (ASSETS / "kernel/eval/validate_ascendc_impl.py").read_bytes()
    # Both AscendC and TileLang AST validators execute cleanly after extraction
    tl_sample = tmp_path / "sample_tl.py"
    tl_sample.write_text(
        "import torch\nimport torch.nn as nn\n"
        "from design.tile_level.relu import build_relu\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        k = build_relu(x.shape[0])\n"
        "        return k(x)\n",
        encoding="utf-8",
    )
    tl_run = subprocess.run(
        [sys.executable, str(extract_root / "skills/ascendc-tilelang-designer/scripts/validate_tilelang_impl.py"), str(tl_sample)],
        capture_output=True,
        text=True,
    )
    assert tl_run.returncode == 0, tl_run.stdout + tl_run.stderr

    # Functional smoke check: `expand_cannbench_cases.py` produces synchronized 1D-5D prime
    # unaligned shapes, medium-scale (>=1e7) stress case, 7 value distributions, and checks the
    # >=50% 512B unaligned ratio (`--strict-ratio`).
    base_jsonl = tmp_path / "base_cases.jsonl"
    out_jsonl = tmp_path / "self_test_cases.jsonl"
    base_jsonl.write_text(
        '{"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [256]}]}\n'
        '{"inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [2, 2, 2, 2, 256]}]}\n',
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable,
            str(producer_skill / "scripts/expand_cannbench_cases.py"),
            str(base_jsonl),
            "-o",
            str(out_jsonl),
            "--strict-ratio",
            "--print-loader",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    expanded_rows = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {"default", "symmetric_small", "type_boundary", "special_values"} <= {
        r["trajevo_range"] for r in expanded_rows
    }
    shapes = [r["inputs"][0]["shape"] for r in expanded_rows]
    assert [1009] in shapes
    assert any(len(sh) == 5 and sh[-1] == 1009 for sh in shapes)
    assert any(
        (sh[0] if len(sh) == 1 else sh[0] * sh[-1]) >= 10_000_000
        or (__import__("math").prod(sh) >= 10_000_000)
        for sh in shapes
    )
    assert "512B unaligned ratio:" in done.stdout
    assert "def get_input_groups():" in done.stdout

    # Coupled multi-input all-aligned suite must trigger `--strict-ratio` failure warning.
    coupled_jsonl = tmp_path / "coupled.jsonl"
    coupled_out = tmp_path / "coupled_out.jsonl"
    coupled_jsonl.write_text(
        '{"inputs": [{"name": "a", "type": "tensor", "dtype": "float16", "shape": [64, 256]}, '
        '{"name": "b", "type": "tensor", "dtype": "float16", "shape": [256, 256]}]}\n',
        encoding="utf-8",
    )
    coupled_done = subprocess.run(
        [
            sys.executable,
            str(producer_skill / "scripts/expand_cannbench_cases.py"),
            str(coupled_jsonl),
            "-o",
            str(coupled_out),
            "--strict-ratio",
        ],
        capture_output=True,
        text=True,
    )
    assert coupled_done.returncode == 1 and "WARNING: 512B unaligned ratio is below target" in coupled_done.stdout

    annotated_model = tmp_path / "annotated_model.py"
    annotated_model.write_text(
        (task / "environment/model.py").read_text(encoding="utf-8")
        + "\nCOVERAGE_CATEGORY = 'Activation'\n"
        + "COVERAGE_MANIFEST = {\n"
        + "    'D-DTYPE-fp16': 2, 'D-SHAPE-ALIGNED': 1, 'D-SHAPE-EDGE': 1,\n"
        + "    'D-VALRANGE-S': 1, 'D-VALRANGE-M': 1, 'D-VALRANGE-L': 1, 'D-VALRANGE-ASYM': 1,\n"
        + "    'D-SPECIAL-INF': 1, 'D-SPECIAL-NAN': 1, 'D-SPECIAL-ZERO': 1, 'D-SPECIAL-DBOUND': 1,\n"
        + "    'D-EXC-DTYPE': 1, 'D-EXC-SHAPE': 1,\n"
        + "}\n",
        encoding="utf-8",
    )
    cov_res = subprocess.run(
        [sys.executable, str(producer_skill / "scripts/coverage_check.py"), str(annotated_model)],
        capture_output=True,
        text=True,
    )
    assert cov_res.returncode == 0, cov_res.stdout + cov_res.stderr


def test_the_case_data_says_how_its_output_is_compared(tmp_path):
    directory = benchmark(tmp_path, names=("7_Cast", "29_AddRmsNormCast", "10_Relu"))
    (directory / "7_Cast.json").write_text(
        '{"type": "non_compute", "inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [3]}]}\n',
        encoding="utf-8")
    found = {o.name: o for o in kernel.operators(directory)}
    assert found["7_Cast"].type == "non_compute" and found["7_Cast"].non_compute
    assert found["29_AddRmsNormCast"].type == "compute" and not found["29_AddRmsNormCast"].non_compute
    assert found["10_Relu"].type == "compute"
    packages = {name: kernel.package(o, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
                for name, o in found.items()}
    assert (packages["7_Cast"] / "tests/task/type").read_text().strip() == "non_compute"
    assert (packages["29_AddRmsNormCast"] / "tests/task/type").read_text().strip() == "compute"
    assert "bit for bit" not in (packages["7_Cast"] / "instruction.md").read_text()


def test_case_data_that_cannot_be_acted_on_is_refused(tmp_path):
    directory = benchmark(tmp_path, names=("7_Cast",))
    line = '{"type": %s, "inputs": []}\n'
    (directory / "7_Cast.json").write_text(line % '"bitwise"', encoding="utf-8")
    with pytest.raises(ConfigError, match="declares type 'bitwise'; the comparisons the verifier has"):
        kernel.operators(directory)
    (directory / "7_Cast.json").write_text(line % '"compute"' + line % '"non_compute"', encoding="utf-8")
    with pytest.raises(ConfigError, match="declares more than one type"):
        kernel.operators(directory)
    (directory / "7_Cast.json").write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 1 is not readable JSON"):
        kernel.operators(directory)


def test_a_package_says_where_it_came_from(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    meta = kernel.imported(task)
    assert meta["source"] == "benchmark" and meta["operator"] == "10_Relu"
    assert meta["type"] == "compute" and meta["image"] == "cann:8"
    assert meta["prepared_cases"] > 1
    assert kernel.imported(tmp_path) is None


def test_an_imported_problem_is_not_asked_for_a_reference_solution(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    cfg = settings("b:1")
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, cfg)
    validate_task(task, cfg, reference=False)
    with pytest.raises(ConfigError, match="missing solution/solve.sh"):
        validate_task(task, cfg)


def test_the_image_must_be_approved(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    cfg = settings("b:1")
    task = kernel.package(operator, tmp_path / "tasks", "unapproved:1", ASSETS,
                          config(harbor={"approved_images": ["b:1"]},
                                 kernel={"sandbox": {"url": "x", "image": "unapproved:1"}}))
    with pytest.raises(ConfigError, match="prebuilt image is not approved"):
        validate_task(task, cfg, reference=False)


def test_naming_an_operator_that_is_not_there_says_what_is(tmp_path):
    found = kernel.operators(benchmark(tmp_path))
    assert [o.name for o in kernel.chosen(found, ["3_LogicalNot", "10_Relu"], None)] == ["3_LogicalNot", "10_Relu"]
    assert [o.name for o in kernel.chosen(found, None, 2)] == ["10_Relu", "11_Sigmoid"]
    with pytest.raises(ConfigError, match="no such operator in the seed directory: 42_Nope"):
        kernel.chosen(found, ["42_Nope"], None)


async def test_import_packages_every_problem_and_hands_each_in(tmp_path, monkeypatch):
    settings_ = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"}], target=3)
    handed = []

    async def submit(self, direction, task, environment=None, assignment=None):
        handed.append((direction, task.name))
        return {"status": "accepted" if task.name != "11_Sigmoid" else "rejected",
                "key": f"rev-{task.name}", "direction": direction,
                "attempts": [{"passed": task.name != "11_Sigmoid"}]}

    monkeypatch.setattr("trajevo.production.submit.Submission.submit", submit)
    result = await kernel.import_tasks(
        store, settings_, "ops", benchmark(tmp_path), "kernel-base:cann8",
        skip_screen=True, skip_dag_dedup=True,
    )
    assert [name for _, name in handed] == ["10_Relu", "11_Sigmoid", "3_LogicalNot"]
    assert result["imported"] == 3
    statuses = {item["operator"]: item["status"] for item in result["tasks"]}
    assert statuses == {"10_Relu": "accepted", "11_Sigmoid": "rejected", "3_LogicalNot": "accepted"}
    refused = [item for item in result["tasks"] if item["operator"] == "11_Sigmoid"][0]
    assert refused["why"] == "the solver did not deliver a working kernel"
    assert (store.workspace("ops") / "tasks/10_Relu/task.toml").is_file()


async def test_import_refuses_a_direction_that_writes_its_own_tasks(tmp_path):
    settings_ = config(harbor={"approved_images": ["b:1"]})
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3}], target=3)
    with pytest.raises(ConfigError, match='give it `"source": "import"`'):
        await kernel.import_tasks(store, settings_, "ops", benchmark(tmp_path), "b:1")


async def test_import_refuses_an_unapproved_base_before_writing_anything(tmp_path):
    settings_ = config(harbor={"approved_images": ["b:1"]})
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"}], target=3)
    with pytest.raises(ConfigError, match="is not approved"):
        await kernel.import_tasks(store, settings_, "ops", benchmark(tmp_path), "nope:1")
    assert not (store.workspace("ops") / "tasks").exists()


def test_an_imported_direction_gets_no_producer(tmp_path):
    from trajevo.production.assignments import plan_next
    settings_ = config()
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"},
        {"id": "other", "title": "other", "brief": "written here", "count": 3}], target=6)
    planned = plan_next(store, settings_, free=4)
    assert {item["direction"] for item in planned} == {"other"}


class Jobs:
    """Harbor jobs, scripted: what each stage returns and which ones were bought at all."""

    def __init__(self, monkeypatch, sub, outcomes):
        self.bought, self.outcomes = [], outcomes

        async def nothing():
            return None

        async def job(key, task, name, root=None):
            self.bought.append(name)
            result = {**self.outcomes[name], "trial": str(sub.store.layout.evaluations / key / name)}
            from trajevo.core.fsutil import write_json
            write_json(sub.store.layout.evaluations / key / f"{name}.json", result)
            return result

        async def review(store, cfg, deployment, key, task, track, tools, settings, required=None):
            return {"graded": True, "passed": True, "failed": [], "feedback": []}

        monkeypatch.setattr(sub, "gateway", nothing)
        monkeypatch.setattr(sub.harbor, "preflight", nothing)
        monkeypatch.setattr(sub.harbor, "job", job)
        monkeypatch.setattr("trajevo.production.submit.review", review)
        monkeypatch.setattr("trajevo.production.submit.make_record",
                            lambda attempt, cfg, secrets, loaded=None, track="harbor": ({"messages": []}, []))
        monkeypatch.setattr("trajevo.production.submit.BACKOFF_S", 0)


PASSED = {"graded": True, "passed": True, "score": 1}
FAILED = {"graded": True, "passed": False, "score": 0}


async def imported_run(tmp_path, monkeypatch, outcomes, names=("10_Relu", "11_Sigmoid")):
    from trajevo.production.submit import Submission
    settings_ = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 2, "source": "import"}], target=2)
    sub = Submission(store, settings_)
    jobs = Jobs(monkeypatch, sub, outcomes)
    reports = []
    for operator in kernel.operators(benchmark(tmp_path, names=names)):
        task = kernel.package(operator, store.workspace("ops") / "tasks", "kernel-base:cann8", ASSETS, settings_)
        reports.append(await sub.submit("ops", task))
    return store, jobs, reports


async def test_an_imported_problem_is_judged_without_a_reference_run(tmp_path, monkeypatch):
    # Stage realistic delivered artifacts in the solver attempt and verify they are archived under
    # `evidence/submissions/<key>/artifacts/` and recorded in `submissions/<key>.json`.
    art_src = tmp_path / "solver_out"
    (art_src / "kernel").mkdir(parents=True)
    (art_src / "model_new_ascendc.py").write_text("class ModelNew: pass\n", encoding="utf-8")
    (art_src / "kernel/op.cpp").write_text("// ok\n", encoding="utf-8")
    (art_src / "performance.json").write_text('{"geomean_speedup": 1.5}\n', encoding="utf-8")

    store, jobs, reports = await imported_run(
        tmp_path,
        monkeypatch,
        {"nop": FAILED, "solver-001": {**PASSED, "artifacts": str(art_src)}},
        names=("10_Relu",),
    )
    assert reports[0]["status"] == "accepted"
    assert jobs.bought == ["nop", "solver-001"]
    assert reports[0]["oracle"]["skipped"] == "imported problem: no reference solution"
    key = reports[0]["key"]
    archived = store.layout.submissions / key / "artifacts"
    assert (archived / "model_new_ascendc.py").is_file()
    assert (archived / "kernel/op.cpp").is_file()
    assert (archived / "performance.json").is_file()
    assert reports[0]["artifacts"] == str(archived)
    assert reports[0]["collected_files"] == ["kernel/op.cpp", "model_new_ascendc.py", "performance.json"]
    saved_sub = json.loads((store.layout.submissions / f"{key}.json").read_text(encoding="utf-8"))
    assert saved_sub["artifacts"] == str(archived)
    assert saved_sub["collected_files"] == ["kernel/op.cpp", "model_new_ascendc.py", "performance.json"]


async def test_doing_nothing_must_still_fail_an_imported_problem(tmp_path, monkeypatch):
    _, jobs, reports = await imported_run(tmp_path, monkeypatch,
                                          {"nop": PASSED, "solver-001": PASSED}, names=("10_Relu",))
    assert reports[0]["status"] == "rejected"
    assert "solver-001" not in jobs.bought


async def test_an_imported_problem_still_needs_the_solver_to_deliver(tmp_path, monkeypatch):
    _, _, reports = await imported_run(tmp_path, monkeypatch,
                                       {"nop": FAILED, "solver-001": FAILED}, names=("10_Relu",))
    assert reports[0]["status"] == "rejected"


async def test_one_benchmarks_problems_do_not_refuse_each_other(tmp_path, monkeypatch):
    _, _, reports = await imported_run(tmp_path, monkeypatch, {"nop": FAILED, "solver-001": PASSED})
    assert [report["status"] for report in reports] == ["accepted", "accepted"]
    assert all("siblings" not in report for report in reports)


async def test_a_task_a_producer_wrote_is_still_checked_against_its_siblings(tmp_path, monkeypatch):
    from trajevo.production.submit import Submission
    settings_ = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings_, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 2, "source": "import"}], target=2)
    sub = Submission(store, settings_)
    Jobs(monkeypatch, sub, {"oracle": PASSED, "nop": FAILED, "solver-001": PASSED})
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, store.workspace("ops") / "tasks", "kernel-base:cann8", ASSETS, settings_)
    (task / "trajevo.json").unlink()
    for copied in ("tests/task", f"tests/{kernel.EVAL_DIR}"):
        shutil.rmtree(task / copied)
    (task / "solution").mkdir()
    (task / "solution/solve.sh").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    report = await sub.submit("ops", task)
    assert "siblings" in report and report["oracle"].get("skipped") is None


def test_the_verifier_entry_point_runs_beside_its_own_files(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    entry = (task / "tests/test.sh").read_text()
    assert 'cd "$(dirname "$0")"' in entry and "exec python3 verify.py" in entry
    assert "/tests" not in entry


DERIVED = REFERENCE.replace(
    'json_path = os.path.join(os.path.dirname(__file__), "10_Relu.json")',
    "json_path = os.path.join(os.path.dirname(__file__),\n"
    "                             os.path.splitext(os.path.basename(__file__))[0] + '.json')")


def opened_case_file(model: Path) -> Path | None:
    """Which case file this reference opens, without needing torch or a device."""
    import builtins
    import importlib.util

    real_open, seen = builtins.open, []

    class Opened(Exception):
        pass

    def tracing(file, *args, **kwargs):
        if str(file).endswith(".json"):
            seen.append(Path(file))
            raise Opened()
        return real_open(file, *args, **kwargs)

    stub = types.ModuleType("torch")
    stub.__getattr__ = lambda name: (lambda *a, **k: None)  # type: ignore[attr-defined]
    stub.nn = types.ModuleType("torch.nn")
    stub.nn.Module = object
    stub.nn.functional = types.ModuleType("torch.nn.functional")
    builtins.open = tracing
    for name, module_ in (("torch", stub), ("torch.nn", stub.nn), ("torch.nn.functional", stub.nn.functional)):
        sys.modules.setdefault(name, module_)
    try:
        spec = importlib.util.spec_from_file_location(f"ref{id(model)}", model)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.get_input_groups()
    except Exception:
        pass
    finally:
        builtins.open = real_open
        for name in ("torch", "torch.nn", "torch.nn.functional"):
            if sys.modules.get(name) in (stub, stub.nn, stub.nn.functional):
                del sys.modules[name]
    return seen[0] if seen else None


def test_a_reference_that_derives_its_case_file_still_finds_it_in_verifier(tmp_path):
    """The verifier renames the reference to `model.py` and places the prepared suite under both
    `<op>.json` and `model.json` inside `tests/task/`."""
    directory = tmp_path / "level0"
    directory.mkdir()
    (directory / "10_Relu.py").write_text(DERIVED, encoding="utf-8")
    (directory / "10_Relu.json").write_text(CASES, encoding="utf-8")
    operator = kernel.operators(directory)[0]
    assert opened_case_file(operator.reference).name == "10_Relu.json"
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
    wanted = opened_case_file(task / "tests/task" / kernel.REFERENCE)
    assert wanted.name == "model.json" and wanted.is_file()
    assert (task / "tests/task/10_Relu.json").is_file()


def test_validate_ascendc_impl_distinguishes_scalar_params_from_tensor_comparisons(tmp_path):
    """Scalar parameters (typed `float`/`int`/`bool` or defaulted to a scalar literal) and
    scalar control-flow guards (`if scaleValue <= 0:`, `if dim < 0:`) must not trigger false
    Type 3 regressions, while actual tensor comparisons (`return x == y`, `mask = x > 0`,
    `~x`) must still be rejected."""
    import subprocess

    validator = ASSETS / "kernel/eval/validate_ascendc_impl.py"

    good = tmp_path / "good_scalar_guard.py"
    good.write_text(
        "import torch\n"
        "import torch.nn as nn\n"
        "torch.ops.load_library('libop.so')\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x: torch.Tensor, scaleValue: float, dim=-1, flag: bool | None = None):\n"
        "        bad = scaleValue <= 0\n"
        "        if dim < 0:\n"
        "            dim = dim + x.dim()\n"
        "        if bad or flag == True:\n"
        "            scaleValue = 1.0\n"
        "        return torch.ops.npu.my_op(x, float(scaleValue), int(dim))\n",
        encoding="utf-8",
    )
    res_good = subprocess.run([sys.executable, str(validator), str(good)], capture_output=True, text=True)
    assert res_good.returncode == 0, res_good.stdout + res_good.stderr

    # Untyped scalar guard inside `if` should also pass
    good_untyped = tmp_path / "good_untyped_guard.py"
    good_untyped.write_text(
        "import torch\n"
        "import torch.nn as nn\n"
        "torch.ops.load_library('libop.so')\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x, scaleValue):\n"
        "        if scaleValue <= 0:\n"
        "            raise ValueError('scale must be positive')\n"
        "        return torch.ops.npu.my_op(x, scaleValue)\n",
        encoding="utf-8",
    )
    res_untyped = subprocess.run([sys.executable, str(validator), str(good_untyped)], capture_output=True, text=True)
    assert res_untyped.returncode == 0, res_untyped.stdout + res_untyped.stderr

    # Real tensor comparison / bitwise invert regression must still fail with Type 3
    bad_cmp = tmp_path / "bad_tensor_cmp.py"
    bad_cmp.write_text(
        "import torch\n"
        "import torch.nn as nn\n"
        "torch.ops.load_library('libop.so')\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x: torch.Tensor, y: torch.Tensor):\n"
        "        _ = torch.ops.npu.my_op(x)\n"
        "        return x == y\n",
        encoding="utf-8",
    )
    res_bad_cmp = subprocess.run([sys.executable, str(validator), str(bad_cmp), "--json"], capture_output=True, text=True)
    assert res_bad_cmp.returncode == 1
    assert json.loads(res_bad_cmp.stdout)["regression_type"] == 3

    bad_inv = tmp_path / "bad_tensor_inv.py"
    bad_inv.write_text(
        "import torch\n"
        "import torch.nn as nn\n"
        "torch.ops.load_library('libop.so')\n"
        "class ModelNew(nn.Module):\n"
        "    def forward(self, x):\n"
        "        _ = torch.ops.npu.my_op(x)\n"
        "        return ~x\n",
        encoding="utf-8",
    )
    res_bad_inv = subprocess.run([sys.executable, str(validator), str(bad_inv), "--json"], capture_output=True, text=True)
    assert res_bad_inv.returncode == 1
    assert json.loads(res_bad_inv.stdout)["regression_type"] == 3


def test_a_case_file_under_another_name_ships_public_subset_and_full_verifier_suite(tmp_path):
    """References like `6_AngleV2.py` read `AngleV2.json` rather than `6_AngleV2.json`. The
    prepared suite expands the file the reference actually reads, exposes only the small public
    subset under `environment/AngleV2.json`, and keeps the full expanded suite in `tests/task/`."""
    directory = tmp_path / "level1"
    directory.mkdir()
    (directory / "6_AngleV2.py").write_text(
        REFERENCE.replace('"10_Relu.json"', '"AngleV2.json"'), encoding="utf-8")
    (directory / "6_AngleV2.json").write_text(CASES * 27, encoding="utf-8")
    (directory / "AngleV2.json").write_text(
        '{"inputs": [{"name": "x", "type": "tensor", "required": true, "dtype": "int32", "shape": [4, 8]}]}\n' * 3,
        encoding="utf-8")
    operator = kernel.operators(directory)[0]
    assert [p.name for p in operator.also] == ["AngleV2.json"] and not operator.absent
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
    public_shipped = (task / "environment/AngleV2.json").read_text()
    assert "int32" in public_shipped and "float16" not in public_shipped
    assert len([line for line in public_shipped.splitlines() if line.strip()]) <= kernel_cases.PUBLIC_CASE_LIMIT
    shipped = (task / "tests/task/AngleV2.json").read_text()
    assert "int32" in shipped and "float16" not in shipped


def test_a_problem_whose_cases_are_nowhere_is_refused_rather_than_judged(tmp_path):
    directory = tmp_path / "level1"
    directory.mkdir()
    (directory / "11_CircularPad.py").write_text(
        REFERENCE.replace('"10_Relu.json"', '"CircularPad.json"'), encoding="utf-8")
    (directory / "11_CircularPad.json").write_text(CASES, encoding="utf-8")
    (directory / "10_Relu.py").write_text(REFERENCE, encoding="utf-8")
    (directory / "10_Relu.json").write_text(CASES, encoding="utf-8")
    found = kernel.operators(directory)
    broken = [o for o in found if o.absent]
    assert [o.name for o in broken] == ["11_CircularPad"]
    assert broken[0].absent == ("CircularPad.json",)
    assert [o.name for o in kernel.chosen(found, None, None)] == ["10_Relu"]
    with pytest.raises(ConfigError, match="11_CircularPad cannot run: its reference reads CircularPad.json"):
        kernel.chosen(found, ["11_CircularPad"], None)
