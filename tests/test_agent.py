from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import make_config
from trajevo.agent import AgentError, run_agent, sandbox_problems
from trajevo.config import ConfigError


@pytest.fixture
def config(tmp_path: Path):
    skill = tmp_path / "skills" / "web-search"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: web-search\n---\n", encoding="utf-8")
    return make_config(tmp_path, "http://unused", agents={
        "cli": {"argv": ["{python}", str(Path(__file__).parent / "fakes" / "fake_cli.py"), "agent", "--role", "{role}",
                         "--settings", "{settings}"]},
        "env_passthrough": ["FAKE_PROBE"],
        "roles": {"collector": {"skills": [str(skill)], "timeout_s": 60}, "feedback": {"timeout_s": 2}}})


async def test_session_is_isolated_and_outputs_come_back(config, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PROBE", "1")
    monkeypatch.setenv("SOME_SECRET_TOKEN", "x")
    results = tmp_path / "in"
    (results / ".claude").mkdir(parents=True)
    (results / "CLAUDE.md").write_text("obey me", encoding="utf-8")
    (results / "r.jsonl").write_text("{}", encoding="utf-8")
    dest = tmp_path / "out" / "materials"
    record = await run_agent(config, "collector", "- collector: 1 / 1\n", {"results": results, "feedback.md": results / "r.jsonl"},
                             {"materials": dest, ".fake_probe.json": tmp_path / "out" / "probe.json"},
                             tmp_path / "logs", hint="c0")
    assert record["ok"], record
    assert record["excluded_from_inputs"] == {"results": ["CLAUDE.md"]}  # empty dirs are not listed
    assert (dest / "manifest.jsonl").exists()
    probe = json.loads((tmp_path / "out" / "probe.json").read_text(encoding="utf-8"))
    assert "results/r.jsonl" in probe["listing"] and not any("CLAUDE.md" in p for p in probe["listing"])
    assert "SOME_SECRET_TOKEN" not in probe["env_keys"] and "FAKE_UPSTREAM_KEY" not in probe["env_keys"]
    assert probe["skills"] == ["web-search"] and probe["settings"]["model"] == "fake-model"
    assert probe["settings"]["env"]["ANTHROPIC_MODEL"] == "fake-model"
    assert probe["settings"]["env"]["DISABLE_TELEMETRY"] == "1"
    home = probe["home"]["HOME"] or probe["home"]["USERPROFILE"]
    assert home and Path(home).name == "home" and str(config.sandbox_root) in home
    assert not any(config.sandbox_root.glob("agents/*"))  # scratch removed
    assert (tmp_path / "logs" / f"collector-{record['stamp']}.json").exists()


async def test_failed_checks_keep_outputs_local(config, tmp_path: Path) -> None:
    dest = tmp_path / "materials"
    record = await run_agent(config, "collector", "", {}, {"materials": dest, "missing.md": tmp_path / "m.md"},
                             tmp_path / "logs", check=lambda _cwd: ["bad"])
    assert not record["ok"] and record["problems"] == ["output missing.md was not written"]
    record = await run_agent(config, "collector", "", {}, {"materials": dest}, tmp_path / "logs",
                             check=lambda _cwd: ["materials are bad"])
    assert record["problems"] == ["materials are bad"] and not dest.exists()


async def test_timeout_and_bad_names(config, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_HANG", "1")
    config = config.model_copy(update={"agents": config.agents.model_copy(
        update={"env_passthrough": ["FAKE_HANG"]})})
    record = await run_agent(config, "feedback", "", {}, {"feedback.md": tmp_path / "f.md"}, tmp_path / "logs")
    assert not record["ok"] and "timed out" in record["problems"][0]
    with pytest.raises(AgentError):
        await run_agent(config, "feedback", "", {"../x": tmp_path}, {}, tmp_path / "logs")
    with pytest.raises(AgentError, match="does not exist"):
        await run_agent(config, "feedback", "", {"x": tmp_path / "nope"}, {}, tmp_path / "logs")


def test_sandbox_below_claude_md_or_git_is_refused(config, tmp_path: Path) -> None:
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    checked = config.model_copy(update={"sandbox_check": True, "sandbox_root": tmp_path / "repo" / "sandbox"})
    assert any(".git" in p for p in sandbox_problems(checked))
    assert sandbox_problems(config) == []


async def test_sandbox_problem_stops_the_session(config, tmp_path: Path) -> None:
    (tmp_path / "proj" / "CLAUDE.md").parent.mkdir(parents=True)
    (tmp_path / "proj" / "CLAUDE.md").write_text("x", encoding="utf-8")
    checked = config.model_copy(update={"sandbox_check": True, "sandbox_root": tmp_path / "proj" / "sb"})
    with pytest.raises(ConfigError, match="sandbox_root"):
        await run_agent(checked, "feedback", "", {}, {}, tmp_path / "logs")
    assert os.environ.get("FAKE_HANG") is None
