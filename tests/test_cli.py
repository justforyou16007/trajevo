from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from conftest import FIXTURES, base_config
from trajevo.cli import EXIT_ERROR, EXIT_GATE, EXIT_OK, main
from trajevo.storage import write_json

ROOT = Path(__file__).resolve().parents[1]


def _config(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(base_config(tmp_path, "http://x", **overrides)), encoding="utf-8")
    return path


def _out(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_check_commands_and_exit_codes(tmp_path: Path, capsys) -> None:
    write_json(tmp_path / "r.json", {"title": "t", "items": [{"id": "a", "text": "x", "kind": "judgment", "critical": True}]})
    assert main(["check", "rubric", str(tmp_path / "r.json")]) == EXIT_OK and _out(capsys)["ok"]
    write_json(tmp_path / "bad.json", {"title": "t", "items": []})
    assert main(["check", "rubric", str(tmp_path / "bad.json")]) == EXIT_GATE
    assert _out(capsys)["problems"]
    write_json(tmp_path / "g.json", {"verdicts": [{"id": "a", "passed": True}]})
    config = _config(tmp_path)
    assert main(["check", "outcome", "--config", str(config), "--rubric", str(tmp_path / "r.json"),
                 "--grades", str(tmp_path / "g.json"), "--write", str(tmp_path / "o.json")]) == EXIT_OK
    assert _out(capsys)["outcome"]["passed"] and json.loads((tmp_path / "o.json").read_text())["passed"]
    assert main(["check", "grade", str(tmp_path / "g.json")]) == EXIT_ERROR  # --rubric missing
    assert "needs --rubric" in _out(capsys)["error"]
    assert main(["check", "skill", str(ROOT / "skills" / "env-adapt")]) == EXIT_OK


def test_check_config_reports_missing_environment(tmp_path: Path, capsys) -> None:
    good = _config(tmp_path)
    assert main(["check", "config", "--config", str(good)]) == EXIT_OK
    data = base_config(tmp_path, "http://x")
    del data["environment"]
    data["external_eval"] = {}
    (tmp_path / "bad.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    capsys.readouterr()
    assert main(["check", "config", "--config", str(tmp_path / "bad.yaml")]) == EXIT_GATE
    problems = " ".join(_out(capsys)["problems"])
    assert "env-adapt" in problems and "task-texts" in problems


def test_layout_and_leakage(tmp_path: Path, capsys) -> None:
    config = _config(tmp_path)
    assert main(["layout", "--config", str(config), "--iter", "2"]) == EXIT_OK
    assert _out(capsys)["iter_dir"].endswith("iter_002")
    task = tmp_path / "task"
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text((FIXTURES / "task_texts" / "bench-002.txt").read_text(), encoding="utf-8")
    assert main(["leakage", "--config", str(config), str(task)]) == EXIT_GATE
    assert not _out(capsys)["tasks"]["task"]["passed"] and (task / "leakage.json").exists()


def test_tool_errors_exit_2(tmp_path: Path, capsys) -> None:
    config = _config(tmp_path)
    assert main(["bundle", "pack-task", "--config", str(config), "--task", str(tmp_path / "nope"), "--out", str(tmp_path / "x.tgz")]) == EXIT_ERROR
    assert "BundleError" in _out(capsys)["error"]
    assert main(["spawn", "close", "--config", str(config), "--handle", str(tmp_path / "nope")]) == EXIT_ERROR
    assert main(["export", "--config", str(config), "--iter", "0"]) == EXIT_ERROR
    capsys.readouterr()
    assert main(["sim", "init", "--dialogue", str(tmp_path / "d.jsonl"), "--instruction", str(tmp_path / "missing.md")]) == EXIT_ERROR


def test_trace_command_and_stats(tmp_path: Path, capsys) -> None:
    config = _config(tmp_path)
    write_json(tmp_path / "r" / "session.json", {"closed": {"drained": True}, "turns": [{"returncode": 0}], "attempt": 1})
    assert main(["trace", "--config", str(config), str(tmp_path / "r")]) == EXIT_GATE
    assert _out(capsys)["status"] == "infra_error"
    assert main(["trace", "--config", str(config), "--stats", str(tmp_path / "r")]) == EXIT_OK
    assert _out(capsys)["by_status"] == {"infra_error": 1}


def test_unknown_command_exits() -> None:
    with pytest.raises(SystemExit):
        main(["frobnicate"])


def test_check_task_and_config_sides(tmp_path: Path, capsys) -> None:
    task = tmp_path / "t"
    (task / "workspace" / ".claude").mkdir(parents=True)
    (task / "workspace" / ".claude" / "settings.json").write_text("{}")
    assert main(["check", "task", str(task)]) == EXIT_GATE
    problems = _out(capsys)["problems"]
    assert "instruction.md" in problems[0] and any("harness" in p and ".claude" in p for p in problems)
    data = base_config(tmp_path, "http://x")
    data["external_eval"] = {}
    data["rollout"] = {**data.get("rollout", {}), "sim_system_file": None}
    (tmp_path / "gen.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["check", "config", "--config", str(tmp_path / "gen.yaml")]) == EXIT_GATE
    capsys.readouterr()
    # the generation side needs no benchmark texts and no simulated-user contract
    assert main(["check", "config", "--side", "generation", "--config", str(tmp_path / "gen.yaml")]) == EXIT_OK



def test_generation_side_config_needs_no_local_fields(tmp_path: Path, capsys) -> None:
    data = base_config(tmp_path, "http://x")
    for key in ("run_root", "pool_path", "external_eval", "roles", "skills", "seed_directions"):
        data.pop(key, None)
    data["rollout"] = {"max_turns": 3}  # no sim_endpoint, no contract
    data["endpoints"] = {k: v for k, v in data["endpoints"].items() if k != "teacher"}
    (tmp_path / "gen.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["check", "config", "--side", "generation", "--config", str(tmp_path / "gen.yaml")]) == EXIT_OK
    capsys.readouterr()
    assert main(["check", "config", "--config", str(tmp_path / "gen.yaml")]) == EXIT_GATE  # but not as local
    problems = " ".join(_out(capsys)["problems"])
    assert "run_root" in problems and "pool_path" in problems and "sim_endpoint" in problems
    assert main(["layout", "--config", str(tmp_path / "gen.yaml"), "--iter", "0"]) == EXIT_ERROR
    assert "run_root is not set" in _out(capsys)["error"]


def test_python_dash_m_and_utf8_output_on_a_gbk_console(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    task = tmp_path / "任务"
    (task / "workspace").mkdir(parents=True)
    env = {**os.environ, "PYTHONIOENCODING": "gbk"}  # what a Chinese Windows console gives
    proc = subprocess.run([sys.executable, "-m", "trajevo", "check", "task", str(task)], capture_output=True, env=env)
    assert proc.returncode == EXIT_GATE, proc.stderr.decode("utf-8", "replace")
    out = json.loads(proc.stdout.decode("utf-8"))  # UTF-8 even though the console says GBK
    assert any("instruction.md" in p for p in out["problems"])
    proc = subprocess.run([sys.executable, "-m", "trajevo", "check", "rubric", str(tmp_path / "缺失.json")],
                          capture_output=True, env=env)
    assert "缺失.json" in proc.stdout.decode("utf-8")
