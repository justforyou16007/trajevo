from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import FIXTURES, make_config
from test_tasks import task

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
    config = make_config(tmp_path, 'http://unused')
    assert run(capsys, 'leakage', str(t), '--inputs', str(config.run_root),
               '--config', str(tmp_path / 'config.yaml'))[0] == EXIT_OK
    (t / "instruction.md").write_text("", encoding="utf-8")
    code, out = run(capsys, "check-env", str(t))
    assert code == EXIT_CHECK and "instruction.md is missing or empty" in out["problems"]
    assert run(capsys, "handoff", str(t), str(tmp_path / "h2"))[0] == EXIT_CHECK


def test_errors_exit_2(tmp_path: Path, capsys) -> None:
    code, out = run(capsys, "leakage", str(task(tmp_path)))
    assert code == EXIT_ERROR and "give --inputs or --texts" in out["error"]
    code, out = run(capsys, "trace", str(tmp_path / "nope"), "--task", str(tmp_path / "missing"))
    assert code == EXIT_ERROR and not out["ok"]


def test_data_does_not_overwrite_handwritten_feedback(tmp_path, capsys, monkeypatch):
    config = make_config(tmp_path, 'http://unused', prepare_inputs=False)
    config.run_root.mkdir()
    config.feedback.write_text('My scenario notes', encoding='utf-8')
    from trajevo import inputs
    async def no_feedback(*args, **kwargs):
        pytest.fail('must not buy feedback or overwrite existing notes')
    monkeypatch.setattr(inputs, 'run_feedback', no_feedback)
    code, record = run(capsys, 'data', '--config', str(tmp_path / 'config.yaml'),
                       '--prompt', 'new request', '--out', str(config.run_root))
    assert code == EXIT_ERROR and 'exists without inputs.json' in record['error']
    assert config.feedback.read_text(encoding='utf-8') == 'My scenario notes'


def test_trace_and_run_errors(tmp_path: Path, capsys) -> None:
    t = task(tmp_path)
    (tmp_path / "out").mkdir()
    code, out = run(capsys, "trace", str(tmp_path / "out"), "--task", str(t), "--transcript", str(tmp_path / "t.md"))
    assert code == EXIT_CHECK and out["report"]["status"] == "infra_error"
    assert (tmp_path / "t.md").read_text(encoding="utf-8").startswith("# Rollout transcript")
    config = make_config(tmp_path, "http://unused", prepare_inputs=False)
    cfg_path = tmp_path / "config.yaml"
    code, out = run(capsys, "feedback", "--config", str(cfg_path), "--out", str(tmp_path / 'prepared'),
                    "--prompt", " ")
    assert code == EXIT_ERROR and "nonempty --prompt" in out["error"]
    assert config.model == "fake-model"


@pytest.mark.parametrize("state,resume,message", [
    ("record", False, "use --resume"),
    ("missing", True, "data.json does not exist"),
    ("corrupt", True, "not a valid run record"),
    ("invalid", True, "not a valid run record"),
    ("orphan", False, "generation state without data.json"),
    ("record", True, "feedback"),
])
def test_data_checks_existing_run_before_feedback(tmp_path, capsys, monkeypatch, state, resume, message):
    config = make_config(tmp_path, "http://unused", prepare_inputs=False)
    if state != "missing":
        config.run_root.mkdir()
    marker = config.run_root / "data.json"
    if state == "record":
        marker.write_text(json.dumps({"feedback_sha256": "abc", "scenarios": {"s01": "scene"}}))
    elif state == "corrupt":
        marker.write_text("{")
    elif state == "invalid":
        marker.write_text("[]")
    elif state == "orphan":
        (config.run_root / "export").mkdir()
    from trajevo import inputs

    async def no_feedback(*args, **kwargs):
        pytest.fail("must reject before starting a paid feedback session")

    monkeypatch.setattr(inputs, "run_feedback", no_feedback)
    argv = ["data", "--config", str(tmp_path / "config.yaml"), "--out", str(config.run_root), "--prompt", "datasets"]
    if resume:
        argv.append("--resume")
    code, out = run(capsys, *argv)
    assert code == EXIT_ERROR and message in out["error"]
