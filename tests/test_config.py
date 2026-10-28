from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from conftest import base_config
from trajevo.config import Config, ConfigError, load_config

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_configs_load_and_are_ascii() -> None:
    for name in ("default.yaml", "dryrun.yaml"):
        path = ROOT / "configs" / name
        path.read_bytes().decode("ascii")  # GBK-safe on Windows
        config = load_config(path)
        assert config.harnesses["student"].endpoint == "student"
    default = load_config(ROOT / "configs" / "default.yaml")
    assert default.environment is None  # filled in by skills/env-adapt
    assert default.harnesses["student"].context_window == 131072
    assert default.export.max_tokens == 131072
    assert default.roles["reviewer"].skills == ["skill-review"]
    dry = load_config(ROOT / "configs" / "dryrun.yaml")
    assert dry.run_root == (ROOT / "runs_dryrun" / "runs").resolve()
    assert dry.template_vars["config_dir"] == str((ROOT / "configs").resolve())


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("mutate,match", [
    (lambda d: d["harnesses"]["student"].update(endpoint="nope"), "unknown endpoint"),
    (lambda d: d["harnesses"]["student"].update(cli="nope"), "unknown cli"),
    (lambda d: d["roles"]["judge"].update(endpoint="nope"), "unknown endpoint"),
    (lambda d: d["roles"]["judge"].update(cli="nope"), "unknown cli"),
    (lambda d: d["rollout"].update(sim_endpoint="nope"), "sim_endpoint"),
    (lambda d: d["harnesses"]["student"].update(context_window=32768, compact_at_tokens=40000), "compact_at_tokens"),
    (lambda d: d["cli_templates"]["student"].update(protocol="openai_responses"), "literal_error|Input should be"),
])
def test_invalid_references(tmp_path: Path, mutate, match: str) -> None:
    data = base_config(tmp_path, "http://x")
    mutate(data)
    with pytest.raises(ValidationError, match=match):
        load_config(_write(tmp_path, data))


def test_isolation_paths(tmp_path: Path) -> None:
    for key, value, match in (
        ("sandbox_root", "runs/sandbox", "sandbox_root"),
        ("skills", {"library_root": "runs/lib"}, "library_root"),
        ("external_eval", {"task_texts_dir": "runs/texts"}, "task_texts_dir"),
    ):
        data = base_config(tmp_path, "http://x")
        data[key] = str(tmp_path / value) if isinstance(value, str) else {k: str(tmp_path / v) for k, v in value.items()}
        with pytest.raises(ValidationError, match=match):
            load_config(_write(tmp_path, data))


def test_requirements_fail_loudly(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    del data["environment"]
    data["external_eval"] = {"task_texts_dir": str(tmp_path / "missing")}
    config = Config.model_validate(data)
    with pytest.raises(ConfigError, match="env-adapt"):
        config.require_environment()
    with pytest.raises(ConfigError, match="task-texts"):
        config.require_task_texts()
    with pytest.raises(ConfigError, match="unknown harness"):
        config.require_harness("nope")


def test_relative_paths_and_gateway_urls(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["run_root"] = "rel/runs"
    data["rollout"] = {"sim_system_file": "contract.md"}
    data["gateway"] = {"host": "0.0.0.0", "port": 9, "public_url": "http://gw:9/", "admin_url": "http://127.0.0.1:9"}
    config = load_config(_write(tmp_path, data))
    assert config.run_root == (tmp_path / "rel" / "runs").resolve()
    assert config.rollout.sim_system_file == (tmp_path / "contract.md").resolve()
    assert config.gateway.url == "http://gw:9" and config.gateway.admin == "http://127.0.0.1:9"
    data["gateway"] = {"port": 7}
    assert load_config(_write(tmp_path, data)).gateway.admin == "http://127.0.0.1:7"


@pytest.mark.parametrize("mutate,match", [
    (lambda d: d["harnesses"]["student"].update(env_passthrough=["FAKE_UPSTREAM_KEY"]), "must not pass secrets"),
    (lambda d: d["roles"]["judge"].update(env_passthrough=["TRAJEVO_GATEWAY_TOKEN"]), "must not pass secrets"),
    (lambda d: d.update(sandbox_max_age_h=1), "sandbox_max_age_h"),
])
def test_secrets_and_sweep_age_are_validated(tmp_path: Path, mutate, match: str) -> None:
    data = base_config(tmp_path, "http://x")
    mutate(data)
    with pytest.raises(ValidationError, match=match):
        load_config(_write(tmp_path, data))


def test_skill_dirs_must_not_overlap_sandbox_or_each_other(tmp_path: Path) -> None:
    for skills, match in (
        ({"library_root": str(tmp_path / "sandbox" / "lib")}, "sandbox_root"),
        ({"repo_dir": str(tmp_path / "lib" / "staging"), "library_root": str(tmp_path / "lib")}, "repo_dir"),
    ):
        data = base_config(tmp_path, "http://x")
        data["skills"] = skills
        with pytest.raises(ValidationError, match=match):
            load_config(_write(tmp_path, data))



def test_secret_check_ignores_case(tmp_path: Path) -> None:
    data = base_config(tmp_path, "http://x")
    data["harnesses"]["student"]["env_passthrough"] = ["fake_upstream_key"]
    with pytest.raises(ValidationError, match="must not pass secrets"):
        load_config(_write(tmp_path, data))


def test_side_endpoints_and_managed_policy(tmp_path: Path) -> None:
    from trajevo.spawn import sandbox_problems

    data = base_config(tmp_path, "http://x")
    config = Config.model_validate(data)
    assert config.side_endpoints("generation") == ["strong", "student"]
    assert "teacher" in config.side_endpoints("local")
    policy = tmp_path / "managed-settings.json"
    policy.write_text("{}")
    checked = Config.model_validate({**data, "sandbox_check": True, "sandbox_root": str(tmp_path.anchor + "trajevo-x"),
                                     "managed_policy_paths": [str(policy)]})
    assert any("managed policy" in p for p in sandbox_problems(checked))


def test_direction_ids_must_differ_beyond_case() -> None:
    from trajevo.schemas import DirectionsFile

    with pytest.raises(ValidationError, match="ignoring case"):
        DirectionsFile.model_validate({"directions": [
            {"id": "Report", "category": "c", "description": "x", "language": "en"},
            {"id": "report", "category": "c", "description": "y", "language": "en"}]})
