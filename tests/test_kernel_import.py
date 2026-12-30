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
    """A configuration whose environments come from `image`, started by a provider.

    Pinned to `instruction_mode: oneshot`: the single-shot brief is the only mode, so these
    tests describe what its task package looks like (its brief, its probe scripts, its
    pre-initialized workspace)."""
    return config(harbor={"approved_images": [image]},
                  kernel={"instruction_mode": "oneshot",
                          "sandbox": {"url": "https://sandbox.invalid/api", "image": image}, **extra})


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
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))
    assert data["schema_version"] == "1.4"
    assert data["verifier"]["environment_mode"] == "separate"
    assert (task / "instruction.md").is_file() and (task / "tests/test.sh").is_file()
    assert not (task / "solution").exists()
    assert data["environment"]["docker_image"] == "cann:8"
    assert data["verifier"]["environment"]["docker_image"] == "cann:8"
    assert not list(task.rglob("Dockerfile"))


def test_all_prepared_cases_are_public_by_default_with_private_split_retained(tmp_path):
    """With `private_case_ratio` at its default 0.0, every prepared verification case is placed in
    the solver-visible public case file; the public/private split mechanism and manifest fields
    remain in place (`private_cases == 0`), and the verifier still reads `prepared_cases.json`."""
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

    # Agent workspace gets the complete prepared suite (public ratio = 1 - 0.0) as public cases.
    public_rows = [
        json.loads(line)
        for line in (task / "environment/10_Relu.json").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(public_rows) > kernel_cases.PUBLIC_CASE_LIMIT
    assert all("trajevo_range" in r for r in public_rows)
    assert not (task / "environment/prepared_cases.json").exists()
    assert (task / "environment/model.json").is_file()
    agent_model = (task / "environment/model.py").read_text(encoding="utf-8")
    assert "class Model" in agent_model and "def get_input_groups" in agent_model
    assert not (task / "environment/CLAUDE.md").exists()
    assert not (task / "environment/.claude").exists()
    assert not (task / "environment/.cannbot").exists()
    assert (task / "environment/10_Relu/model.py").is_file()
    assert (task / "environment/10_Relu/build_probe.py").is_file()

    # Verifier workspace holds the full public + hidden private prepared suite and judging scripts.
    verifier_model = (task / "tests/task/model.py").read_text(encoding="utf-8")
    assert "def get_input_groups" in verifier_model
    prepared_rows = [
        json.loads(line)
        for line in (task / "tests/task/prepared_cases.json").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert prepared_rows == public_rows
    assert {"default", "symmetric_small", "type_boundary", "special_values"} <= {
        r["trajevo_range"] for r in prepared_rows
    }
    meta = kernel.imported(task)
    assert meta["public_cases"] == meta["prepared_cases"] == len(prepared_rows)
    assert meta["private_cases"] == 0 and meta["private_case_ratio"] == 0.0
    assert (task / "tests/task/operator").read_text(encoding="utf-8").strip() == "10_Relu"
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
    manifest_before = json.loads((bound_dir / "manifest.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in (bound_dir / "prepared_cases.json").read_text(encoding="utf-8").splitlines() if line.strip()]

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
    assert (first_task / "tests/task/prepared_cases.json").read_text(encoding="utf-8") == (
        second_task / "tests/task/prepared_cases.json"
    ).read_text(encoding="utf-8")
    assert json.loads((bound_dir / "manifest.json").read_text(encoding="utf-8")) == manifest_before


def test_only_sources_are_collected_never_the_agents_build(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    data = tomllib.loads((task / "task.toml").read_text(encoding="utf-8"))
    kernel_artifact = [a for a in data["artifacts"] if isinstance(a, dict)][0]
    assert kernel_artifact["source"] == "kernel"
    assert "build" in kernel_artifact["exclude"] and "dist" in kernel_artifact["exclude"]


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
    assert (packages["7_Cast"] / "tests/task/type").read_text(encoding="utf-8").strip() == "non_compute"
    assert (packages["29_AddRmsNormCast"] / "tests/task/type").read_text(encoding="utf-8").strip() == "compute"
    assert "bit for bit" not in (packages["7_Cast"] / "instruction.md").read_text(encoding="utf-8")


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
    seeds = benchmark(tmp_path)
    report = tmp_path / "conversion.json"
    report.write_text('[{"seed":"10_Relu","level":"level1"}]', encoding="utf-8")
    (seeds / "11_Sigmoid.json").write_text(CASES + json.dumps({"difficulty": 2, **json.loads(CASES)}),
                                           encoding="utf-8")
    (seeds / "3_LogicalNot.proto.yaml").write_text("difficulty: L3\n", encoding="utf-8")
    result = await kernel.import_tasks(
        store, settings_, "ops", seeds, "kernel-base:cann8",
        skip_screen=True, skip_dag_dedup=True, levels_file=report,
    )
    assert [name for _, name in handed] == ["10_Relu", "11_Sigmoid", "3_LogicalNot"]
    assert result["imported"] == 3
    assert [(t["level"], t["level_source"]) for t in result["tasks"]] == [
        ("L1", "levels_file"), ("L2", "cases"), ("L3", "proto"),
    ]
    assert not (tmp_path / ".trajevo/kernel_level").exists()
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


async def test_level_directory_is_preserved_through_submission_and_export(tmp_path, monkeypatch):
    from trajevo.data.export import collect, rl_data, sft_lines
    from trajevo.production.submit import Submission

    cfg = settings(screen_enabled=False)
    store = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 1, "source": "import"}])
    seeds = benchmark(tmp_path, names=("10_Relu",)).rename(tmp_path / "level4")
    sub = Submission(store, cfg)
    Jobs(monkeypatch, sub, {"nop": FAILED, "solver-001": PASSED})
    monkeypatch.setattr("trajevo.production.submit.Submission", lambda *_: sub)
    monkeypatch.setattr("trajevo.production.submit.make_record", lambda *args: (
        {"fingerprint": "test", "segments": [{"kind": "main", "messages": [], "tools": []}]}, []))
    result = await kernel.import_tasks(store, cfg, "ops", seeds)
    task = result["tasks"][0]
    assert task["status"] == "accepted" and task["level_source"] == "directory"
    records, rollouts, *_ = collect(store, cfg)
    for item in (records[0], rollouts[0], next(sft_lines(records))):
        assert item["meta"]["level"] == "L4" and item["meta"]["pass_rate"] == 1.0
    assert rl_data(store, cfg, [task["revision"]])[0][0]["level"] == "L4"


@pytest.mark.parametrize("response", ["not JSON", '{"level":"L6"}', '{"level":"L2"}'])
async def test_missing_level_requires_valid_evidence_before_packaging(tmp_path, monkeypatch, response):
    from trajevo.production import kernel_dag

    cfg = settings(screen_enabled=False)
    store = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 1, "source": "import"}])
    seeds = benchmark(tmp_path, names=("10_Relu",))

    async def invalid(*args):
        return response, False

    monkeypatch.setattr(kernel.kernel_screen, "judge_message", invalid)
    with pytest.raises(ConfigError, match="difficulty grading failed for 10_Relu"):
        await kernel.import_tasks(store, cfg, "ops", seeds)
    assert not (tmp_path / ".trajevo/kernel_level/10_Relu.json").exists()
    assert not (tmp_path / ".trajevo/kernel_cases/10_Relu").exists()
    assert not kernel_dag.load_known_dags(tmp_path)


async def test_conflicting_seed_levels_are_not_overwritten(tmp_path):
    cfg = settings(screen_enabled=False)
    store = run_at(tmp_path, cfg, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 1, "source": "import"}])
    seeds = benchmark(tmp_path, names=("10_Relu",))
    cases = seeds / "10_Relu.json"
    original = '{"level":"L2","inputs":[]}\n{"difficulty":3,"inputs":[]}\n'
    cases.write_text(original, encoding="utf-8")
    with pytest.raises(ConfigError, match="conflicting levels for 10_Relu"):
        await kernel.import_tasks(store, cfg, "ops", seeds)
    assert cases.read_text(encoding="utf-8") == original
    assert not (tmp_path / ".trajevo/kernel_level").exists()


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
    entry = (task / "tests/test.sh").read_text(encoding="utf-8")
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
    res_good = subprocess.run([sys.executable, str(validator), str(good)], capture_output=True, text=True, encoding="utf-8", errors="replace")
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
    res_untyped = subprocess.run([sys.executable, str(validator), str(good_untyped)], capture_output=True, text=True, encoding="utf-8", errors="replace")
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
    res_bad_cmp = subprocess.run([sys.executable, str(validator), str(bad_cmp), "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace")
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
    res_bad_inv = subprocess.run([sys.executable, str(validator), str(bad_inv), "--json"], capture_output=True, text=True, encoding="utf-8", errors="replace")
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
    public_shipped = (task / "environment/AngleV2.json").read_text(encoding="utf-8")
    assert "int32" in public_shipped and "float16" not in public_shipped
    shipped = (task / "tests/task/AngleV2.json").read_text(encoding="utf-8")
    assert public_shipped == shipped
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
