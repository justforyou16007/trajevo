from __future__ import annotations

import socket
import sys
import shutil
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
from trajevo.fsutil import copy_tree, write_json  # noqa: E402
from trajevo.preparation import corpus_digest, request_for  # noqa: E402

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
    """Execution must use its configured key rather than this unrelated host credential."""
    monkeypatch.setenv("FAKE_UPSTREAM_KEY", "unrelated-host-key")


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
    return ["{python}", str(FAKE_CLI), "harness", *extra]


def exec_config(tmp_path: Path, upstream_url: str, **overrides: Any) -> Path:
    endpoint = {"upstream": upstream_url, "api_key": UPSTREAM_KEY}
    data: dict[str, Any] = {
        "endpoints": {"main": endpoint, "sim": endpoint},
        "harnesses": {"default": {"endpoint": "main", "timeout_s": 120, "command": fake_harness()}},
        "sim": {"endpoint": "sim", "done_marker": "[DONE]"},
        "scratch_root": str(tmp_path / "exec-scratch"),
        "scratch_check": False,  # pytest temp dirs live under HOME; test_exec_local covers the check
    }
    data.update(overrides)
    path = tmp_path / "exec.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def make_config(tmp_path: Path, upstream_url: str, exec_overrides: dict[str, Any] | None = None,
                *, out: Path | None = None, prepare_inputs: bool = True,
                feedback_source: Path | None = None, corpus_source: Path | None = None,
                **overrides: Any) -> Config:
    exec_path = exec_config(tmp_path, upstream_url, **(exec_overrides or {}))
    data: dict[str, Any] = {
        "prompts_dir": str(REPO / "prompts"),
        "model": "fake-model",
        'calibrate': {'attempts': 4, 'low': 0.25, 'high': 0.75},
        "sandbox_root": str(tmp_path / "sandbox"),
        "sandbox_check": False,  # pytest temp dirs live under HOME; test_agent covers the check
        "agents": {
            "command": ["{python}", str(FAKE_CLI), "agent", "--role", "{role}"],
            "roles": {"feedback": {"skills": [str(REPO / "skills/feedback")]}},
        },
        "executor": {
            "backend": "local", "config": str(exec_path),
            "env_passthrough": ["FAKE_UPSTREAM_KEY"],
            "timeout_s": 300,
        },
        "execution": {"infra_retries": 1, "verify_parallel": 4, "local_verifier": True},
        "export": {"compaction_markers": ["summarize the conversation so far"], "max_tokens": None},
    }
    # Unit tests may inject failing subprocesses without exposing command templates in YAML.
    commands = {}
    for section, field in [('executor', 'command'), ('executor', 'solve_command'),
                           ('execution', 'runtime_command'), ('hub', 'env_command')]:
        if field in overrides.get(section, {}):
            overrides[section] = dict(overrides[section])
            commands[section, field] = overrides[section].pop(field)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = {**data[key], **value}
        else:
            data[key] = value
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = load_config(path, out=out or tmp_path / 'runs')
    if prepare_inputs:
        config.run_root.mkdir(parents=True, exist_ok=True)
        feedback_source = Path(feedback_source or FIXTURES / 'feedback.md')
        if feedback_source.resolve() != config.feedback:
            shutil.copyfile(feedback_source, config.feedback)
        copy_tree(corpus_source or FIXTURES / 'task_texts', config.benchmark_texts_dir)
        write_json(config.run_root / 'inputs.json', {'request': request_for('fixture inputs'),
                   'references': {'status': 'ready', 'reason': 'fixture source tasks'},
                   'corpus_sha256': corpus_digest(config.benchmark_texts_dir)})
    for (section, field), command in commands.items():
        setattr(getattr(config, section), '_' + field, command)
    return config
