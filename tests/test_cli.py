from __future__ import annotations

import json
from pathlib import Path

from conftest import FIXTURES, make_config
from test_generate import task

from trajevo.cli import EXIT_CHECK, EXIT_ERROR, EXIT_OK, main


def run(capsys, *argv: str) -> tuple[int, dict]:
    code = main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_check_env_handoff_and_leakage(tmp_path: Path, capsys) -> None:
    t = task(tmp_path)
    assert run(capsys, "check-env", str(t)) == (EXIT_OK, {"ok": True, "problems": []})
    code, out = run(capsys, "handoff", str(t), str(tmp_path / "h"), "--id", "abc")
    assert code == EXIT_OK and out["components"] == ["instruction", "workspace"]
    assert json.loads((tmp_path / "h" / "handoff.json").read_text(encoding="utf-8"))["handoff_id"] == "abc"
    code, out = run(capsys, "leakage", str(t), "--texts", str(FIXTURES / "task_texts"))
    assert code == EXIT_OK and out["max_containment"] < 0.3
    (t / "instruction.md").write_text("", encoding="utf-8")
    code, out = run(capsys, "check-env", str(t))
    assert code == EXIT_CHECK and "instruction.md is missing or empty" in out["problems"]
    assert run(capsys, "handoff", str(t), str(tmp_path / "h2"))[0] == EXIT_CHECK


def test_errors_exit_2(tmp_path: Path, capsys) -> None:
    code, out = run(capsys, "leakage", str(task(tmp_path)))
    assert code == EXIT_ERROR and "give --config or --texts" in out["error"]
    code, out = run(capsys, "trace", str(tmp_path / "nope"), "--task", str(tmp_path / "missing"))
    assert code == EXIT_ERROR and not out["ok"]


def test_trace_and_run_errors(tmp_path: Path, capsys) -> None:
    t = task(tmp_path)
    (tmp_path / "out").mkdir()
    code, out = run(capsys, "trace", str(tmp_path / "out"), "--task", str(t), "--transcript", str(tmp_path / "t.md"))
    assert code == EXIT_CHECK and out["report"]["status"] == "infra_error"
    assert (tmp_path / "t.md").read_text(encoding="utf-8").startswith("# Rollout transcript")
    config = make_config(tmp_path, "http://unused", feedback=None)
    cfg_path = tmp_path / "config.yaml"
    code, out = run(capsys, "run", "--config", str(cfg_path), "--iter", "1", "--only", "accept")
    assert code == EXIT_ERROR and "run the generate stage first" in out["error"]
    code, out = run(capsys, "run", "--config", str(cfg_path), "--iter", "1", "--only", "generate,bogus")
    assert code == EXIT_ERROR and "unknown stages" in out["error"]
    code, out = run(capsys, "run", "--config", str(cfg_path), "--iter", "1", "--only", "generate")
    assert code == EXIT_ERROR and "needs a feedback.md" in out["error"]
    code, out = run(capsys, "feedback", "--config", str(cfg_path), "--results", str(tmp_path / "nope"),
                    "--out", str(tmp_path / "f.md"))
    assert code == EXIT_ERROR and "do not exist" in out["error"]
    assert config.model == "fake-model"
