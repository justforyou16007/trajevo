from __future__ import annotations

import json
from pathlib import Path

import pytest

from test_trajectory import SYS, call, say, tool, user, write_log
from trajevo.cli import main
from trajevo.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def test_segments_command(tmp_path: Path, capsys) -> None:
    a1 = call("sh", {"cmd": "ls"})
    log = write_log(tmp_path / "g.jsonl", [([SYS, user("task")], a1, True), ([SYS, user("task"), a1, tool("x")], say("ok"), True)])
    transcript = tmp_path / "t.md"
    assert main(["segments", "--log", str(log), "--transcript", str(transcript)]) == 0
    out = capsys.readouterr().out
    lines = out.strip().splitlines()
    assert "#0 main" in lines[0] and json.loads(lines[-2])["n_calls"] == 2
    assert json.loads(lines[-1]) == {"rollout_issues": []}
    assert transcript.read_text(encoding="utf-8").startswith("# Rollout transcript")


def test_status_command(capsys) -> None:
    config_path = ROOT / "configs" / "dryrun.yaml"
    config = load_config(config_path)
    assert main(["status", "--config", str(config_path), "--iter", "999"]) == 0
    out = capsys.readouterr().out
    assert "eval" in out and "pending" in out
    assert not (config.run_root / "iter_999").exists()


def test_run_rejects_unknown_stage() -> None:
    with pytest.raises(ValueError, match="unknown stages"):
        main(["run", "--config", str(ROOT / "configs" / "dryrun.yaml"), "--iter", "0", "--stages", "nope"])
