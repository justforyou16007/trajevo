from __future__ import annotations

import socket
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from aiohttp import web

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
sys.path.insert(0, str(TESTS / "fakes"))

import fake_upstream  # noqa: E402

from trajevo.config import Config  # noqa: E402
from trajevo.gateway import Gateway, RegistryResolver  # noqa: E402

FIXTURES = TESTS / "fixtures"
FAKE_CLI = TESTS / "fakes" / "fake_cli.py"
ADMIN_TOKEN = "test-admin-token"
UPSTREAM_KEY = "real-upstream-secret"
ROLES = ("feedback", "designer", "env_builder", "validator", "judge")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator's environment: admin token + the real upstream credential."""
    monkeypatch.setenv("TRAJEVO_GATEWAY_TOKEN", ADMIN_TOKEN)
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


def base_config(tmp_path: Path, upstream_url: str, gateway_port: int | None = None, **overrides: Any) -> dict[str, Any]:
    fake = ["{python}", str(FAKE_CLI)]
    endpoint = {"upstream": upstream_url, "api_key_env": "FAKE_UPSTREAM_KEY"}
    data: dict[str, Any] = {
        "run_root": str(tmp_path / "runs"),
        "pool_path": str(tmp_path / "pool" / "sft.jsonl"),
        "sandbox_root": str(tmp_path / "sandbox"),
        "sandbox_check": False,  # pytest temp dirs live under HOME; test_spawn covers the check
        "seed_directions": str(FIXTURES / "seeds.json"),
        "environment": {
            "compaction_markers": ["summarize the conversation"],
            "claude_config_dir_env": "CLAUDE_CONFIG_DIR",
            "home_env_vars": ["HOME", "USERPROFILE"],
            "compaction_env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "{compact_at_tokens}"},
        },
        "cli_templates": {
            "claude": {"argv": [*fake, "teacher", "--role", "{role}", "--settings", "{settings_file}"]},
            "student": {"argv": [*fake, "student", "--settings", "{settings_file}"]},
            "student_resume": {"argv": [*fake, "student", "--settings", "{settings_file}", "--resume", "{session_id}"]},
        },
        "endpoints": {
            "student": {**endpoint, "model": "fake-student"},
            "strong": {**endpoint, "model": "fake-strong"},
            "teacher": {**endpoint, "model": "fake-teacher"},
        },
        "roles": {r: {"cli": "claude", "timeout_s": 60} for r in ROLES},
        "harnesses": {
            "student": {"cli": "student", "resume_cli": "student_resume", "endpoint": "student", "timeout_s": 60},
            "strong": {"cli": "student", "resume_cli": "student_resume", "endpoint": "strong", "timeout_s": 60},
        },
        "gateway": {"host": "127.0.0.1", "port": gateway_port or free_port()},
        "external_eval": {"results_dir": str(FIXTURES / "results"), "task_texts_dir": str(FIXTURES / "task_texts")},
        "skills": {"repo_dir": str(REPO / "skills"), "library_root": str(tmp_path / "skills_lib")},
        "rollout": {"sim_system_file": str(FIXTURES / "sim_contract.md"), "max_turns": 3, "sim_endpoint": "teacher"},
        "export": {"max_tokens": 131072},
    }
    data.update(overrides)
    return data


@pytest.fixture
def write_config(tmp_path: Path) -> Callable[..., Path]:
    def write(upstream_url: str, **overrides: Any) -> Path:
        path = tmp_path / "config.yaml"
        path.write_text(yaml.safe_dump(base_config(tmp_path, upstream_url, **overrides)), encoding="utf-8")
        return path

    return write


class Env:
    """A running gateway + config for one test."""

    def __init__(self, config: Config, gateway: Gateway, resolver: RegistryResolver, upstream_app: web.Application):
        self.config = config
        self.gateway = gateway
        self.resolver = resolver
        self.upstream_app = upstream_app


async def start_env(tmp_path: Path, upstream: tuple[str, web.Application], **overrides: Any) -> Env:
    port = free_port()
    config = Config.model_validate(base_config(tmp_path, upstream[0], gateway_port=port, **overrides))
    resolver = RegistryResolver()
    gateway = Gateway(config.endpoints, resolver, admin_token=ADMIN_TOKEN)
    await gateway.start("127.0.0.1", port)
    return Env(config, gateway, resolver, upstream[1])


@pytest.fixture
async def env(upstream, tmp_path: Path) -> AsyncIterator[Env]:
    environment = await start_env(tmp_path, upstream)
    try:
        yield environment
    finally:
        await environment.gateway.stop()
