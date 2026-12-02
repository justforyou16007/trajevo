from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tomllib
import types

import pytest

from conftest import config, run_at

from trajevo.core.config import ConfigError
from trajevo.evaluation.harbor import validate_task
from trajevo.production import kernel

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
CASES = '{"inputs": [{"name": "x", "type": "tensor", "required": true, "dtype": "float16", "shape": [3]}]}\n'


def benchmark(tmp_path: Path, names=("10_Relu", "11_Sigmoid", "3_LogicalNot")) -> Path:
    """A seed directory shaped like the benchmark's: a reference and its cases, side by side."""
    directory = tmp_path / "level0"
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / f"{name}.py").write_text(REFERENCE.replace("10_Relu", name), encoding="utf-8")
        (directory / f"{name}.json").write_text(CASES, encoding="utf-8")
        # The benchmark keeps the unreduced case list beside the one the reference reads.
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
    assert not (task / "solution").exists()  # nobody holds a correct kernel for a thousand operators
    # Neither side builds an image: the provider starts them, on machines this cannot reach.
    assert data["environment"]["docker_image"] == "cann:8"
    assert data["verifier"]["environment"]["docker_image"] == "cann:8"
    assert not list(task.rglob("Dockerfile"))


def test_the_agent_is_given_the_problem_and_the_verifier_its_own_copy(tmp_path):
    """A reference the agent could edit would decide its own verdict."""
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    assert (task / "environment/model.py").read_text() == (task / "tests/task/model.py").read_text()
    assert (task / "tests/task/operator").read_text().strip() == "10_Relu"
    assert (task / "tests/verify.py").is_file()
    # Both sides hold the judging scripts: the agent checks its own work with the ones it is judged by.
    for side in ("environment", "tests"):
        assert (task / side / kernel.EVAL_DIR / "evaluate_ascendc.sh").is_file()


def test_only_sources_are_collected_never_the_agents_build(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    data = tomllib.loads((task / "task.toml").read_text())
    kernel_artifact = [a for a in data["artifacts"] if isinstance(a, dict)][0]
    assert kernel_artifact["source"] == "kernel"
    assert "build" in kernel_artifact["exclude"] and "dist" in kernel_artifact["exclude"]


def test_the_agent_works_where_the_device_is(tmp_path):
    """Its own machine has the NPU, so what a trajectory records is what an operator developer
    types. An agent that had to send its work elsewhere to build it would teach a tool that exists
    nowhere but here."""
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    told = (task / "instruction.md").read_text()
    assert "borrow" not in told and "gpuctl" not in told  # nothing of ours in the trajectory
    assert "bash eval/evaluate_ascendc.sh ." in told
    assert "This machine has the NPU" in told


def test_the_case_data_says_how_its_output_is_compared(tmp_path):
    """Never the operator's name: an `AddRmsNormCast` computes, and a `broadcast_tensors` holds
    `cast` by accident. Judging a computing operator bit for bit rejects every correct kernel."""
    directory = benchmark(tmp_path, names=("7_Cast", "29_AddRmsNormCast", "10_Relu"))
    (directory / "7_Cast.json").write_text(
        '{"type": "non_compute", "inputs": [{"name": "x", "type": "tensor", "dtype": "float16", "shape": [3]}]}\n',
        encoding="utf-8")
    found = {o.name: o for o in kernel.operators(directory)}
    assert found["7_Cast"].type == "non_compute" and found["7_Cast"].non_compute
    # Names that look like the other kind change nothing; saying nothing means tolerances.
    assert found["29_AddRmsNormCast"].type == "compute" and not found["29_AddRmsNormCast"].non_compute
    assert found["10_Relu"].type == "compute"
    packages = {name: kernel.package(o, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
                for name, o in found.items()}
    assert (packages["7_Cast"] / "tests/task/type").read_text().strip() == "non_compute"
    assert (packages["29_AddRmsNormCast"] / "tests/task/type").read_text().strip() == "compute"
    assert "bit for bit" in (packages["7_Cast"] / "instruction.md").read_text()


def test_case_data_that_cannot_be_acted_on_is_refused(tmp_path):
    directory = benchmark(tmp_path, names=("7_Cast",))
    line = '{"type": %s, "inputs": []}\n'
    (directory / "7_Cast.json").write_text(line % '"bitwise"', encoding="utf-8")
    with pytest.raises(ConfigError, match="declares type 'bitwise'; the comparisons the verifier has"):
        kernel.operators(directory)
    # The comparison is chosen once for all of an operator's cases, so two answers have no meaning.
    (directory / "7_Cast.json").write_text(line % '"compute"' + line % '"non_compute"', encoding="utf-8")
    with pytest.raises(ConfigError, match="declares more than one type"):
        kernel.operators(directory)
    (directory / "7_Cast.json").write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="line 1 is not readable JSON"):
        kernel.operators(directory)


def test_a_package_says_where_it_came_from(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    assert kernel.imported(task) == {"source": "benchmark", "operator": "10_Relu",
                                     "type": "compute", "image": "cann:8"}
    assert kernel.imported(tmp_path) is None  # a task a producer wrote says nothing


def test_an_imported_problem_is_not_asked_for_a_reference_solution(tmp_path):
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    cfg = settings("b:1")
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, cfg)
    validate_task(task, cfg, reference=False)  # it has none, and never claims to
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
    """Each is evaluated on its own, so one the solver cannot do leaves the rest alone."""
    settings = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"}], target=3)
    handed = []

    async def submit(self, direction, task, environment=None, assignment=None):
        handed.append((direction, task.name))
        return {"status": "accepted" if task.name != "11_Sigmoid" else "rejected",
                "key": f"rev-{task.name}", "direction": direction,
                "attempts": [{"passed": task.name != "11_Sigmoid"}]}

    monkeypatch.setattr("trajevo.production.submit.Submission.submit", submit)
    result = await kernel.import_tasks(store, settings, "ops", benchmark(tmp_path), "kernel-base:cann8")
    assert [name for _, name in handed] == ["10_Relu", "11_Sigmoid", "3_LogicalNot"]
    assert result["imported"] == 3
    statuses = {item["operator"]: item["status"] for item in result["tasks"]}
    assert statuses == {"10_Relu": "accepted", "11_Sigmoid": "rejected", "3_LogicalNot": "accepted"}
    refused = [item for item in result["tasks"] if item["operator"] == "11_Sigmoid"][0]
    assert refused["why"] == "the solver did not deliver a working kernel"
    assert (store.workspace("ops") / "tasks/10_Relu/task.toml").is_file()


async def test_import_refuses_a_direction_that_writes_its_own_tasks(tmp_path):
    settings = config(harbor={"approved_images": ["b:1"]})
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3}], target=3)
    with pytest.raises(ConfigError, match='give it `"source": "import"`'):
        await kernel.import_tasks(store, settings, "ops", benchmark(tmp_path), "b:1")


async def test_import_refuses_an_unapproved_base_before_writing_anything(tmp_path):
    settings = config(harbor={"approved_images": ["b:1"]})
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"}], target=3)
    with pytest.raises(ConfigError, match="is not approved"):
        await kernel.import_tasks(store, settings, "ops", benchmark(tmp_path), "nope:1")
    assert not (store.workspace("ops") / "tasks").exists()


def test_an_imported_direction_gets_no_producer(tmp_path):
    """Its tasks come from a benchmark; the next version gives it producers of its own."""
    from trajevo.production.assignments import plan_next
    settings = config()
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 3, "source": "import"},
        {"id": "other", "title": "other", "brief": "written here", "count": 3}], target=6)
    planned = plan_next(store, settings, free=4)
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
        monkeypatch.setattr("trajevo.production.submit.trajectory",
                            lambda attempt, cfg, secrets, loaded=None, track="harbor": ([{"messages": []}], []))
        monkeypatch.setattr("trajevo.production.submit.BACKOFF_S", 0)


PASSED = {"graded": True, "passed": True, "score": 1}
FAILED = {"graded": True, "passed": False, "score": 0}


async def imported_run(tmp_path, monkeypatch, outcomes, names=("10_Relu", "11_Sigmoid")):
    from trajevo.production.submit import Submission
    settings = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 2, "source": "import"}], target=2)
    sub = Submission(store, settings)
    jobs = Jobs(monkeypatch, sub, outcomes)
    reports = []
    for operator in kernel.operators(benchmark(tmp_path, names=names)):
        task = kernel.package(operator, store.workspace("ops") / "tasks", "kernel-base:cann8", ASSETS, settings)
        reports.append(await sub.submit("ops", task))
    return store, jobs, reports


async def test_an_imported_problem_is_judged_without_a_reference_run(tmp_path, monkeypatch):
    """Nobody holds a correct kernel for a thousand operators; getting them is what the run is for."""
    _, jobs, reports = await imported_run(tmp_path, monkeypatch,
                                          {"nop": FAILED, "solver-001": PASSED}, names=("10_Relu",))
    assert reports[0]["status"] == "accepted"
    assert jobs.bought == ["nop", "solver-001"]  # the reference is never run, because there is none
    assert reports[0]["oracle"]["skipped"] == "imported problem: no reference solution"


async def test_doing_nothing_must_still_fail_an_imported_problem(tmp_path, monkeypatch):
    """It is what proves the judging is not giving marks away, now that no reference is run."""
    _, jobs, reports = await imported_run(tmp_path, monkeypatch,
                                          {"nop": PASSED, "solver-001": PASSED}, names=("10_Relu",))
    assert reports[0]["status"] == "rejected"
    assert "solver-001" not in jobs.bought  # nothing more is bought once the judging looks broken


async def test_an_imported_problem_still_needs_the_solver_to_deliver(tmp_path, monkeypatch):
    _, _, reports = await imported_run(tmp_path, monkeypatch,
                                       {"nop": FAILED, "solver-001": FAILED}, names=("10_Relu",))
    assert reports[0]["status"] == "rejected"


async def test_one_benchmarks_problems_do_not_refuse_each_other(tmp_path, monkeypatch):
    """They resemble each other by construction, so the check for a repeated request would refuse
    the benchmark after its first task."""
    _, _, reports = await imported_run(tmp_path, monkeypatch, {"nop": FAILED, "solver-001": PASSED})
    assert [report["status"] for report in reports] == ["accepted", "accepted"]
    assert all("siblings" not in report for report in reports)


async def test_a_task_a_producer_wrote_is_still_checked_against_its_siblings(tmp_path, monkeypatch):
    """Skipping that check is about imported problems, not about this run being lenient."""
    from trajevo.production.submit import Submission
    settings = config(harbor={"approved_images": ["kernel-base:cann8"]})
    store = run_at(tmp_path, settings, directions=[
        {"id": "ops", "title": "ops", "brief": "operators", "count": 2, "source": "import"}], target=2)
    sub = Submission(store, settings)
    Jobs(monkeypatch, sub, {"oracle": PASSED, "nop": FAILED, "solver-001": PASSED})
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, store.workspace("ops") / "tasks", "kernel-base:cann8", ASSETS, settings)
    # As a producer would have written it: no marker, a reference solution, and no copy of the
    # problem under tests/ (which is what the marker justifies).
    (task / "trajevo.json").unlink()
    for copied in ("tests/task", f"tests/{kernel.EVAL_DIR}", f"environment/{kernel.EVAL_DIR}"):
        shutil.rmtree(task / copied)
    (task / "solution").mkdir()
    (task / "solution/solve.sh").write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    report = await sub.submit("ops", task)
    assert "siblings" in report and report["oracle"].get("skipped") is None


def test_the_judging_scripts_travel_with_the_task(tmp_path):
    """So the image needs nothing prepared in it: a requirement that can only be checked on the
    machine with the accelerators fails late and reads as the agent's fault."""
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "whatever:1", ASSETS, settings("whatever:1"))
    for side in ("environment", "tests"):
        for name in ("evaluate_ascendc.sh", "verification_ascendc.py", "validate_ascendc_impl.py"):
            assert (task / side / kernel.EVAL_DIR / name).is_file()


def test_the_verifier_entry_point_runs_beside_its_own_files(tmp_path):
    """Harbor uploads the directory wherever the environment's workspace is, so nothing may assume
    an absolute path."""
    operator = kernel.operators(benchmark(tmp_path, names=("10_Relu",)))[0]
    task = kernel.package(operator, tmp_path / "tasks", "cann:8", ASSETS, settings())
    entry = (task / "tests/test.sh").read_text()
    assert 'cd "$(dirname "$0")"' in entry and "exec python3 verify.py" in entry
    assert "/tests" not in entry


# A reference that derives its case file from its own filename, as 161 of the benchmark's do. The
# verifier requires the reference to be called `model.py`, so the rename changes what it asks for.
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

    # The benchmark's references import torch at the top; what is under test is only which path
    # they open, so a stand-in that accepts anything gets them that far without it.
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


def test_a_reference_that_derives_its_case_file_still_finds_it(tmp_path):
    """Renaming the reference to `model.py` changes what such a reference asks for, so the one case
    file is written under both names."""
    directory = tmp_path / "level0"
    directory.mkdir()
    (directory / "10_Relu.py").write_text(DERIVED, encoding="utf-8")
    (directory / "10_Relu.json").write_text(CASES, encoding="utf-8")
    operator = kernel.operators(directory)[0]
    assert opened_case_file(operator.reference).name == "10_Relu.json"
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
    wanted = opened_case_file(task / "environment" / kernel.REFERENCE)
    assert wanted.name == "model.json" and wanted.is_file()  # the rename, served
    assert (task / "environment/10_Relu.json").is_file()     # and the name most references use


def test_a_case_file_under_another_name_is_shipped_as_it_is(tmp_path):
    """Some references read a differently named file holding a different set of cases. Writing our
    own file under that name would judge the operator on cases it never asked for."""
    directory = tmp_path / "level1"
    directory.mkdir()
    (directory / "6_AngleV2.py").write_text(
        REFERENCE.replace('"10_Relu.json"', '"AngleV2.json"'), encoding="utf-8")
    (directory / "6_AngleV2.json").write_text(CASES * 27, encoding="utf-8")
    (directory / "AngleV2.json").write_text(CASES * 10, encoding="utf-8")  # what it actually reads
    operator = kernel.operators(directory)[0]
    assert [p.name for p in operator.also] == ["AngleV2.json"] and not operator.absent
    task = kernel.package(operator, tmp_path / "tasks", "b:1", ASSETS, settings("b:1"))
    for side in ("environment", "tests/task"):
        shipped = (task / side / "AngleV2.json").read_text()
        assert len(shipped.splitlines()) == 10, "its own cases, not ours under its name"


def test_a_problem_whose_cases_are_nowhere_is_refused_rather_than_judged(tmp_path):
    """Judged as a task it would read as the solver being unable to write a kernel, which is not
    what went wrong: the benchmark is missing the file its own reference reads."""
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
    # Taking the directory leaves it out; naming it says why.
    assert [o.name for o in kernel.chosen(found, None, None)] == ["10_Relu"]
    with pytest.raises(ConfigError, match="11_CircularPad cannot run: its reference reads CircularPad.json"):
        kernel.chosen(found, ["11_CircularPad"], None)
