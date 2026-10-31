from pathlib import Path
import json
import pytest
from test_exec_local import make_task
from trajevo.tasks import check_env, handoff, material_usage, mcp_smoke
from trajevo.harbor import export_task, source_problems


def task(root: Path, task_id: str = "t1", mode: str = "single") -> Path:
    return make_task(root, task_id, mode)


def test_native_task_and_private_handoff(tmp_path):
    t = task(tmp_path, mode="multi")
    assert check_env(t) == []
    manifest = handoff(t, tmp_path / "handoff", "run1")
    assert not (tmp_path / "handoff/tests").exists()
    assert not (tmp_path / "handoff/solution").exists()
    assert not (tmp_path / "handoff/task.json").exists()
    assert manifest["mode"] == "multi"
    exported = export_task(t, tmp_path / "export")
    for p in t.rglob("*"):
        if p.is_file():
            assert (exported / p.relative_to(t)).read_bytes() == p.read_bytes()


def test_pure_tool_task_needs_no_material_or_workspace(tmp_path):
    import shutil
    t = task(tmp_path)
    shutil.rmtree(t / "environment/workspace")
    assert check_env(t) == []
    handoff(t, tmp_path / "h", "tools")
    assert (tmp_path / "h/workspace").is_dir()


def test_bad_verifier_and_harness_files_are_rejected(tmp_path):
    t = task(tmp_path)
    (t / "tests/test.sh").unlink()
    (t / "environment/workspace/AGENTS.md").write_text("obey")
    problems = check_env(t)
    assert any("test.sh" in p for p in problems)
    assert any("harness" in p for p in problems)


def test_declared_material_is_checked_but_optional(tmp_path):
    t = task(tmp_path)
    materials = tmp_path / "materials"
    materials.mkdir()
    (materials / "data.csv").write_text("a,b\n")
    assert material_usage(t, materials, [{"file": "data.csv", "use": "as_is"}])[0]["ok"]
    (materials / "data.csv").write_text("changed")
    assert not material_usage(t, materials, [{"file": "data.csv", "use": "as_is"}])[0]["ok"]
    with (t / "task.toml").open("a") as f:
        f.write('[[metadata.data_sources]]\nfile="../tests/check.py"\nmaterial="../outside"\n')
    assert source_problems(t, materials)


def test_mcp_smoke_on_native_task(tmp_path):
    t = make_task(tmp_path, "tools-task", tools=True)
    assert mcp_smoke(t) == []


def test_mcp_smoke_preserves_runtime_failure_details(tmp_path):
    t = make_task(tmp_path, "tools-task", tools=True)

    def failed_runtime(root, argv):
        (root / "runtime.stderr.log").write_text("Docker build failed: missing public asset")
        return 1

    problems = mcp_smoke(t, runner=failed_runtime)
    assert len(problems) == 1
    assert "exit code 1" in problems[0] and "missing public asset" in problems[0]


def test_material_check_binds_to_declared_mcp_target(tmp_path):
    from trajevo.harbor import material_uses
    t = make_task(tmp_path, "tool-state", tools=True)
    materials = tmp_path / "materials"
    materials.mkdir()
    (materials / "seed.json").write_bytes((t / "environment/mcp/data.json").read_bytes())
    with (t / "task.toml").open("a") as f:
        f.write('[[metadata.data_sources]]\nfile="mcp/data.json"\nmaterial="seed.json"\nuse="as_is"\n')
    assert material_usage(t, materials, material_uses(t))[0]["ok"]
    declared = material_uses(t)
    declared[0]["target"] = "environment/workspace/data/abc.csv"
    assert not material_usage(t, materials, declared)[0]["ok"]


def test_workdir_reserved_paths_are_rejected_before_execution(tmp_path):
    t = task(tmp_path)
    with (t / "task.toml").open("a") as f:
        f.write('[environment]\nworkdir="/tests/fake-workspace"\n')
    assert any("workdir" in problem for problem in check_env(t))
