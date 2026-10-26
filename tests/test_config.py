from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from conftest import base_config
from trajevo.config import load_config

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_configs_load() -> None:
    for name in ("default.yaml", "dryrun.yaml"):
        config = load_config(ROOT / "configs" / name)
        assert config.harnesses["student"].endpoint == "student"
    dry = load_config(ROOT / "configs" / "dryrun.yaml")
    assert dry.run_root == (ROOT / "runs_dryrun" / "runs").resolve()
    assert dry.eval.heldout_runs == (ROOT / "runs_dryrun" / "heldout_runs").resolve()
    assert dry.template_vars["config_dir"] == str((ROOT / "configs").resolve())


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_missing_role_rejected(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    del data["roles"]["judge"]
    with pytest.raises(ValidationError, match="roles.judge"):
        load_config(_write(tmp_path, data))


def test_unknown_endpoint_rejected(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["harnesses"]["student"]["endpoint"] = "nope"
    with pytest.raises(ValidationError, match="unknown endpoint"):
        load_config(_write(tmp_path, data))


def test_harness_needs_rollout_template(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["cli_templates"]["teacher_only"] = {"teacher": {"argv": ["x"]}}
    data["harnesses"]["strong"]["cli"] = "teacher_only"
    with pytest.raises(ValidationError, match="no rollout template"):
        load_config(_write(tmp_path, data))


def test_relative_paths_resolved_against_config(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["run_root"] = "rel/runs"
    data["eval"]["heldout_dir"] = "secret"
    config = load_config(_write(tmp_path, data))
    assert config.run_root == (tmp_path / "rel" / "runs").resolve()
    assert config.eval.heldout_dir == (tmp_path / "secret").resolve()


def test_gateway_url_default_and_override(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["gateway"] = {"host": "0.0.0.0", "port": 9, "public_url": "http://gw:9/"}
    assert load_config(_write(tmp_path, data)).gateway.url == "http://gw:9"
    data["gateway"] = {"port": 7}
    assert load_config(_write(tmp_path, data)).gateway.url == "http://127.0.0.1:7"


def test_sandbox_and_heldout_runs_must_be_outside_run_root(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["sandbox_root"] = str(tmp_path / "runs" / "sandbox")
    with pytest.raises(ValidationError, match="sandbox_root"):
        load_config(_write(tmp_path, data))
    data = base_config(tmp_path, "http://x")
    data["eval"]["heldout_out_dir"] = str(tmp_path / "runs" / "held")
    with pytest.raises(ValidationError, match="heldout_out_dir"):
        load_config(_write(tmp_path, data))
    data = base_config(tmp_path, "http://x")
    data["eval"]["heldout_dir"] = str(tmp_path / "runs" / "heldout")
    data["eval"]["heldout_out_dir"] = str(tmp_path / "elsewhere")
    with pytest.raises(ValidationError, match="heldout_dir must not be inside run_root"):
        load_config(_write(tmp_path, data))


def test_heldout_runs_default_is_next_to_heldout(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    del data["eval"]["heldout_out_dir"]
    data["eval"]["heldout_dir"] = str(tmp_path / "secure" / "heldout")
    assert load_config(_write(tmp_path, data)).eval.heldout_runs == tmp_path / "secure" / "heldout_runs"


def test_unsupported_rollout_protocol_rejected(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["cli_templates"]["claude_local"] = {"rollout": {"argv": ["claude"], "protocol": "anthropic"}}
    data["harnesses"]["student"]["cli"] = "claude_local"
    with pytest.raises(ValidationError, match="speaks 'anthropic'"):
        load_config(_write(tmp_path, data))


def test_compaction_threshold_below_window(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["harnesses"]["student"].update({"context_window": 32768, "compact_at_tokens": 40000})
    with pytest.raises(ValidationError, match="compact_at_tokens"):
        load_config(_write(tmp_path, data))
