from __future__ import annotations

import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp import web

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
EXEC_SCRIPTS = REPO / "skills" / "exec-local" / "scripts"
sys.path.insert(0, str(TESTS / "fakes"))
sys.path.insert(0, str(EXEC_SCRIPTS))

import fake_upstream  # noqa: E402

from trajevo.config import Config, load_config  # noqa: E402

FIXTURES = TESTS / "fixtures"
FAKE_CLI = TESTS / "fakes" / "fake_cli.py"
RUN_PY = EXEC_SCRIPTS / "run.py"
UPSTREAM_KEY = "real-upstream-secret"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's environment holds the real upstream credential."""
    monkeypatch.setenv("FAKE_UPSTREAM_KEY", UPSTREAM_KEY)


@pytest.fixture
async def upstream() -> AsyncIterator[tuple[str, web.Application]]:
    app = fake_upstream.make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        yield f"http://127.0.0.1:{port}", app
    finally:
        await runner.cleanup()


def fake_harness(*extra: str) -> list[str]:
    return ["{python}", str(FAKE_CLI), "harness", "--settings", "{settings}", "--mcp-config", "{mcp_config}", *extra]


def exec_config(tmp_path: Path, upstream_url: str, **overrides: Any) -> Path:
    endpoint = {"upstream": upstream_url, "api_key_env": "FAKE_UPSTREAM_KEY"}
    data: dict[str, Any] = {
        "endpoints": {"main": endpoint, "sim": endpoint},
        "harnesses": {"default": {"endpoint": "main", "timeout_s": 120, "argv": fake_harness(),
                                  "resume_argv": fake_harness("--resume", "{session_id}")}},
        "sim": {"endpoint": "sim", "done_marker": "[DONE]"},
        "scratch_root": str(tmp_path / "exec-scratch"),
        "scratch_check": False,  # pytest temp dirs live under HOME; test_exec_local covers the check
    }
    data.update(overrides)
    path = tmp_path / "exec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def make_config(tmp_path: Path, upstream_url: str, exec_overrides: dict[str, Any] | None = None,
                **overrides: Any) -> Config:
    exec_path = exec_config(tmp_path, upstream_url, **(exec_overrides or {}))
    data: dict[str, Any] = {
        "run_root": str(tmp_path / "runs"),
        "prompts_dir": str(REPO / "prompts"),
        "model": "fake-model",
        "feedback": str(FIXTURES / "feedback.md"),
        "materials_dir": str(FIXTURES / "materials"),
        "results_dir": str(FIXTURES / "results"),
        "benchmark_texts_dir": str(FIXTURES / "task_texts"),
        "sandbox_root": str(tmp_path / "sandbox"),
        "sandbox_check": False,  # pytest temp dirs live under HOME; test_agent covers the check
        "agents": {
            "cli": {"argv": ["{python}", str(FAKE_CLI), "agent", "--role", "{role}", "--settings", "{settings}"]},
            "roles": {"builder": {"skills": [str(REPO / "skills" / "mcp-template")]}},
        },
        "executor": {
            "command": ["{python}", str(RUN_PY), "--config", str(exec_path), "--harness", "{harness}",
                        "--model", "{model}", "--run-id", "{handoff_id}-{attempt}", "{handoff}", "{out}"],
            "env_passthrough": ["FAKE_UPSTREAM_KEY"],
            "timeout_s": 300,
        },
        "generation": {"max_scenarios": 3, "variants_per_scenario": 3, "max_tasks": 8},
        "pipeline": {"attempts": 2, "agent_retries": 1, "infra_retries": 1,
                     "concurrency": {"refine": 3, "build": 4, "execute": 4, "judge": 4}},
        "export": {"compaction_markers": ["summarize the conversation so far"], "max_tokens": None},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return load_config(path)
