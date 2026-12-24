from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

VERIFY = Path(__file__).resolve().parents[1] / "src/trajevo/resources/kernel/verify.py"
INFRASTRUCTURE = 2

AST_CHECK = "validate_ascendc_impl.py"
MEASURE = "measure.py"


def scripted_measure(place: Path, report: dict | None, code: int, log: Path) -> None:
    """A stand-in `measure.py`: records its call environment and prints the JSON report `verify.py`
    reads, exiting with `code`."""
    body = (
        f"import json, os, pathlib\n"
        f"pathlib.Path({str(log)!r}).open('a').write(json.dumps(["
        f"{MEASURE!r}, os.environ.get('TRAJEVO_OP', ''), os.environ.get('TRAJEVO_NON_COMPUTE', '')"
        f"]) + '\\n')\n"
        + (f"print(json.dumps({report!r}))\n" if report is not None else "")
        + f"raise SystemExit({code})\n"
    )
    place.write_text(body, encoding="utf-8")


def layout(tmp_path: Path, delivered: bool = True, kernel_files: bool = True,
           kind: str | None = "compute", degenerate: bool = False) -> dict[str, Path]:
    task, artifacts, eval_dir = tmp_path / "task", tmp_path / "artifacts", tmp_path / "eval"
    for directory in (task, artifacts, eval_dir):
        directory.mkdir(parents=True, exist_ok=True)
    (task / "model.py").write_text("class Model: pass\n", encoding="utf-8")
    (task / "prepared_cases.json").write_text('{"inputs": []}\n', encoding="utf-8")
    (task / "operator").write_text("10_Relu\n", encoding="utf-8")
    if kind is not None:
        (task / "type").write_text(kind + "\n", encoding="utf-8")
    (eval_dir / AST_CHECK).write_text(
        f'import json, pathlib, sys\n'
        f'pathlib.Path({str(tmp_path / "calls.jsonl")!r}).open("a").write(json.dumps([{AST_CHECK!r}]) + "\\n")\n'
        f"raise SystemExit(int('torch.relu' in open(sys.argv[1]).read()))\n", encoding="utf-8")
    if delivered:
        body = "class ModelNew: pass  # torch.relu\n" if degenerate else "class ModelNew: pass\n"
        (artifacts / "model_new_ascendc.py").write_text(body, encoding="utf-8")
        kernel = artifacts / "kernel"
        (kernel / "op_host").mkdir(parents=True, exist_ok=True)
        if kernel_files:
            (kernel / "op_host/relu.cpp").write_text("// host\n", encoding="utf-8")
        (kernel / "build").mkdir(exist_ok=True)
        (kernel / "build/relu.so").write_text("stale\n", encoding="utf-8")
    return {"task": task, "artifacts": artifacts, "eval": eval_dir, "measure": tmp_path / MEASURE}


PASS_REPORT = {"compiled": True, "passed": True, "cases": 5, "proved": 5, "failed": 0, "results": []}
FAIL_REPORT = {"compiled": True, "passed": False, "cases": 5, "proved": 4, "failed": 1,
               "results": [{"case": 2, "origin": "type_boundary", "status": "failed",
                            "why": "output: mean relative error 1.2e-02 (limit 9.766e-04)"}]}


def judge(tmp_path: Path, report: dict | None = PASS_REPORT, code: int = 0, **changes) -> tuple[int, str, dict | None]:
    places = layout(tmp_path, **changes)
    scripted_measure(places["measure"], report, code, tmp_path / "calls.jsonl")
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_MEASURE": str(places["measure"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    scored = json.loads(reward.read_text()) if reward.is_file() else None
    return done.returncode, done.stdout + done.stderr, scored


def calls(tmp_path: Path) -> list[list[str]]:
    log = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def test_a_kernel_that_compiles_and_matches_scores_one(tmp_path):
    code, _, scored = judge(tmp_path, PASS_REPORT, 0)
    assert code == 0 and scored == {"task_completed_correctly": 1, "partial_credit": 1.0}


def test_a_kernel_whose_numbers_are_wrong_scores_zero(tmp_path):
    code, output, scored = judge(tmp_path, FAIL_REPORT, 0)
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "failed" in output and "type_boundary" in output


def test_an_implementation_that_falls_back_to_torch_is_never_measured(tmp_path):
    code, output, scored = judge(tmp_path, PASS_REPORT, 0, degenerate=True)
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "does not use an AscendC kernel" in output
    assert [c[0] for c in calls(tmp_path)] == [AST_CHECK]


@pytest.mark.parametrize(("host_source", "denied", "diagnostic"), [
    ("at::Tensor histc(at::Tensor x) { return at::histc(x, 8); }", True, "at::histc"),
    ("namespace t = ::torch; namespace api = t; using api::sort; "
     "auto f(at::Tensor x) { auto op = &sort; return op(x); }", True, "torch::sort"),
    ("using namespace at; auto f(Tensor x) { return histc(x, 8); }", True, "histc"),
    ("namespace t = at; t::Tensor f(t::Tensor* x) { return x->contiguous().histc(8); }", True, "histc"),
    ("using Tensor = torch::Tensor; auto f(const Tensor& x) { "
     "const auto& y = x; return y.index_select(0, x); }", True, "index_select"),
    ("auto f(at::Tensor x) { return at::empty_like(x).relu(); }", True, "relu"),
    ("auto f(at::Tensor x) { return at::_ops::histc::call(x, 8); }", True, "at::_ops::histc::call"),
    ('''auto f(at::Tensor x) {
        // at::histc(x, 8);
        /* torch::sum(x); */
        const char* hint = R"foo(torch::histc("literal"))foo";
        auto opt = at::TensorOptions().dtype(x.scalar_type()).device(x.device());
        auto sizes = x.sizes();
        auto y = at::empty(sizes, opt);
        y.copy_(x.reshape(sizes));
        y.data_ptr<float>();
        EXEC_KERNEL_CMD(k, 1, x, y);
        return y;
    }''', False, "copy_"),
])
def test_host_check_is_shared_by_skill_and_verifier(tmp_path, host_source, denied, diagnostic):
    places = layout(tmp_path)
    model = places["artifacts"] / "model_new_ascendc.py"
    model.write_text("import demo_ext\nclass ModelNew:\n    def forward(self, x):\n        return demo_ext.run(x)\n")
    (model.parent / "kernel/op_host/histc.cpp").write_text(host_source)
    device = model.parent / "kernel/op_kernel"
    device.mkdir()
    (device / "histc.cpp").write_text("void HistcKernel() { AscendC::DataCopyPad(a, b, params, pad); }")

    canonical = VERIFY.parent / "eval" / AST_CHECK
    (places["eval"] / AST_CHECK).write_bytes(canonical.read_bytes())
    skill_script = tmp_path / AST_CHECK
    with tarfile.open(VERIFY.parent / "cannbot/skills.tar.gz") as archive:
        bundled = archive.extractfile(f"skills/ascendc-translator/scripts/{AST_CHECK}")
        assert bundled is not None
        skill_script.write_bytes(bundled.read())
    self_check = subprocess.run([sys.executable, str(skill_script), str(model), "--json"],
                                capture_output=True, text=True, check=False)
    result = json.loads(self_check.stdout)
    assert result["valid"] is not denied
    assert self_check.returncode == int(denied)
    assert any("DataCopyPad" in item["call"] for item in result["warnings"])
    diagnostics = result["checks"]["no_forbidden_host_ops"]["violations"] if denied else result["warnings"]
    assert any(item["file"] == "kernel/op_host/histc.cpp" and item["call"] == diagnostic for item in diagnostics)
    if denied:
        assert result["regression_type"] == 3

    scripted_measure(places["measure"], PASS_REPORT, 0, tmp_path / "calls.jsonl")
    reward = tmp_path / "reward.json"
    verifier = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                              env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                                   "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                                   "TRAJEVO_EVAL": str(places["eval"]), "TRAJEVO_MEASURE": str(places["measure"]),
                                   "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    assert verifier.returncode == 0, verifier.stdout + verifier.stderr
    assert json.loads(reward.read_text())["task_completed_correctly"] == int(not denied)
    assert bool(calls(tmp_path)) is not denied


def test_a_refusal_that_explains_itself_with_nothing_is_still_a_refusal(tmp_path):
    places = layout(tmp_path, degenerate=True)
    (places["eval"] / AST_CHECK).write_text("raise SystemExit(1)\n", encoding="utf-8")
    scripted_measure(places["measure"], PASS_REPORT, 0, tmp_path / "calls.jsonl")
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_MEASURE": str(places["measure"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    assert done.returncode == 0
    assert json.loads(reward.read_text())["task_completed_correctly"] == 0
    assert "without saying why" in done.stdout + done.stderr
    assert not calls(tmp_path)


def test_delivering_nothing_is_a_failed_task_not_a_broken_one(tmp_path):
    code, output, scored = judge(tmp_path, PASS_REPORT, 0, delivered=False)
    assert code == 0 and scored["task_completed_correctly"] == 0
    assert "delivered no" in output
    assert not calls(tmp_path)


def test_an_empty_kernel_directory_is_a_failed_task(tmp_path):
    code, output, scored = judge(tmp_path, PASS_REPORT, 0, kernel_files=False)
    assert code == 0 and scored["task_completed_correctly"] == 0 and "empty kernel" in output


def test_judging_that_could_not_run_leaves_the_task_unscored(tmp_path):
    places = layout(tmp_path)
    assert not places["measure"].exists()
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run([sys.executable, str(VERIFY)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "TRAJEVO_TASK": str(places["task"]),
                               "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
                               "TRAJEVO_EVAL": str(places["eval"]),
                               "TRAJEVO_MEASURE": str(places["measure"]),
                               "TRAJEVO_REWARD": str(reward), "TRAJEVO_WORK": str(tmp_path / "work")})
    assert done.returncode == INFRASTRUCTURE
    assert not reward.is_file()
    assert "INFRASTRUCTURE ERROR" in done.stdout + done.stderr


def test_measure_unusable_exit_leaves_the_task_unscored(tmp_path):
    code, output, scored = judge(tmp_path, {"usable": False, "why": "reference crashed on all cases"}, INFRASTRUCTURE)
    assert code == INFRASTRUCTURE and scored is None
    assert "reference crashed on all cases" in output


def test_the_kernel_is_built_again_from_the_delivered_sources(tmp_path):
    judge(tmp_path, PASS_REPORT, 0)
    sent = tmp_path / "work/10_Relu"
    assert (sent / "kernel/op_host/relu.cpp").is_file()
    assert not (sent / "kernel/build").exists()
    assert (sent / "model.py").is_file() and (sent / "prepared_cases.json").is_file()


def test_a_wrong_answer_never_reads_as_the_grader_failing(tmp_path):
    judge(tmp_path, FAIL_REPORT, 0)
    details = json.loads((tmp_path / "logs/verifier/reward-details.json").read_text())
    assert "reason" in details and not {"error", "errors"} & set(details)


def test_the_declared_type_chooses_the_comparison(tmp_path):
    judge(tmp_path, PASS_REPORT, 0, kind="non_compute")
    measuring = [c for c in calls(tmp_path) if c[0] == MEASURE][0]
    assert measuring == [MEASURE, "10_Relu", "1"]


def test_without_that_type_the_comparison_is_within_tolerances(tmp_path):
    for kind in ("compute", None):
        spot = tmp_path / str(kind)
        spot.mkdir()
        judge(spot, PASS_REPORT, 0, kind=kind)
        measuring = [c for c in calls(spot) if c[0] == MEASURE][0]
        assert measuring == [MEASURE, "10_Relu", ""]


def test_a_type_naming_no_comparison_leaves_the_task_unscored(tmp_path):
    code, output, scored = judge(tmp_path, PASS_REPORT, 0, kind="bitwise")
    assert code == INFRASTRUCTURE and scored is None
    assert "names no comparison" in output


def test_verifier_overlays_canonical_skeleton_mechanism_files_before_compile(tmp_path):
    """When `tests/task/skeleton/kernel/` exists, `verify.py:assemble()` must overwrite the
    agent-delivered CMakeLists.txt / setup.py / torch_kernel_helper.h with the canonical ones
    while preserving the agent's op_host / op_kernel / register.cpp / ops.h sources."""
    places = layout(tmp_path)
    # Agent tampered with CMakeLists.txt and setup.py, and added real kernel code
    (places["artifacts"] / "kernel/CMakeLists.txt").write_text("# tampered debug build\n", encoding="utf-8")
    (places["artifacts"] / "kernel/setup.py").write_text("# tampered setup\n", encoding="utf-8")
    (places["artifacts"] / "kernel/op_kernel").mkdir(parents=True, exist_ok=True)
    (places["artifacts"] / "kernel/op_kernel/custom_relu.cpp").write_text("// real kernel\n", encoding="utf-8")

    # Canonical skeleton mechanism staged by `kernel.py:package()` inside `tests/task/skeleton/`
    skel_kernel = places["task"] / "skeleton/kernel"
    (skel_kernel / "utils").mkdir(parents=True, exist_ok=True)
    (skel_kernel / "CMakeLists.txt").write_text("# canonical release cmake\n", encoding="utf-8")
    (skel_kernel / "setup.py").write_text("# canonical setup\n", encoding="utf-8")
    (skel_kernel / "utils/torch_kernel_helper.h").write_text("// canonical helper\n", encoding="utf-8")

    scripted_measure(places["measure"], PASS_REPORT, 0, tmp_path / "calls.jsonl")
    reward = tmp_path / "logs/verifier/reward.json"
    done = subprocess.run(
        [sys.executable, str(VERIFY)],
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            "TRAJEVO_TASK": str(places["task"]),
            "TRAJEVO_ARTIFACTS": str(places["artifacts"]),
            "TRAJEVO_EVAL": str(places["eval"]),
            "TRAJEVO_MEASURE": str(places["measure"]),
            "TRAJEVO_REWARD": str(reward),
            "TRAJEVO_WORK": str(tmp_path / "work"),
        },
    )
    assert done.returncode == 0
    work_kernel = tmp_path / "work/10_Relu/kernel"
    assert (work_kernel / "CMakeLists.txt").read_text(encoding="utf-8") == "# canonical release cmake\n"
    assert (work_kernel / "setup.py").read_text(encoding="utf-8") == "# canonical setup\n"
    assert (work_kernel / "utils/torch_kernel_helper.h").read_text(encoding="utf-8") == "// canonical helper\n"
    # Agent's actual implementation files stay untouched
    assert (work_kernel / "op_host/relu.cpp").read_text(encoding="utf-8") == "// host\n"
    assert (work_kernel / "op_kernel/custom_relu.cpp").read_text(encoding="utf-8") == "// real kernel\n"

