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
sys.path.insert(0, str(TESTS / "fakes"))

import fake_upstream  # noqa: E402

FIXTURES = TESTS / "fixtures"
FAKE_CLI = TESTS / "fakes" / "fake_cli.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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


def base_config(tmp_path: Path, upstream_url: str, **overrides: Any) -> dict[str, Any]:
    teacher = {
        "argv": ["{python}", str(FAKE_CLI), "teacher", "--role", "{role}"],
        "stdin": True,
    }
    rollout = {
        "argv": ["{python}", str(FAKE_CLI), "rollout", "--base-url", "{base_url}", "--model", "{model}",
                 "--rollout-id", "{rollout_id}"],
        "stdin": True,
    }
    data: dict[str, Any] = {
        "run_root": str(tmp_path / "runs"),
        "pool_path": str(tmp_path / "pool" / "sft.jsonl"),
        "sandbox_root": str(tmp_path / "sandbox"),
        "seed_directions": str(FIXTURES / "seeds.json"),
        "eval": {
            "diagnostic_dir": str(FIXTURES / "eval" / "diagnostic"),
            "heldout_dir": str(FIXTURES / "eval" / "heldout"),
            "heldout_out_dir": str(tmp_path / "heldout_runs"),
            "k": 1,
        },
        "endpoints": {
            "student": {"upstream": upstream_url, "model": "fake-student"},
            "strong": {"upstream": upstream_url, "model": "fake-strong"},
        },
        "gateway": {"host": "127.0.0.1", "port": free_port()},
        "roles": {r: {"cli": "fake", "timeout_s": 60} for r in ("feedback", "designer", "env_builder", "validator", "judge")},
        "harnesses": {
            "student": {"cli": "fake", "endpoint": "student", "timeout_s": 60},
            "strong": {"cli": "fake", "endpoint": "strong", "timeout_s": 60},
        },
        "cli_templates": {"fake": {"teacher": teacher, "rollout": rollout}},
        "rollout": {"k_student": 4, "k_strong": 1},
        "export": {"max_tokens": 32768},
        "trajectory": {"compaction_markers": ["summarize the conversation"]},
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
