from __future__ import annotations

from pathlib import Path
import socket
import sys

from aiohttp import web
import pytest

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
FIXTURES = TESTS / "fixtures"
sys.path.insert(0, str(TESTS / "fakes"))
import fake_upstream


def free_port() -> int:
    with socket.socket() as connection:
        connection.bind(("127.0.0.1", 0))
        return connection.getsockname()[1]


@pytest.fixture(autouse=True)
def unrelated_host_key(monkeypatch):
    monkeypatch.setenv("FAKE_UPSTREAM_KEY", "unrelated-host-key")
    # Tests may run inside a Paseo agent; a desk conversation is only what a test sets up.
    monkeypatch.delenv("PASEO_AGENT_ID", raising=False)


@pytest.fixture(autouse=True)
def native_checks_pass(request, monkeypatch):
    """Unit fixtures are minimal tasks; tests marked native_harbor run the real lint code."""
    if "native_harbor" not in request.keywords:
        async def clean(self, task):
            return []
        monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.lint", clean)


def config(**overrides):
    """A configuration for tests: one fake endpoint, the defaults otherwise."""
    from trajevo.core.config import Config
    return Config.model_validate({"endpoints": {"main": {"upstream": "https://example.invalid"}}, **overrides})


def run_at(tmp_path, cfg=None, name="run", directions=None, references=None, target=None):
    """A run with directions, a target (the shares added up) and declared references, as the desk
    leaves it before `start`."""
    from trajevo.core.fsutil import write_json
    from trajevo.core.state import Store
    store = Store.create(tmp_path / "runs" / name, cfg or config(), "Generate operations tasks", [])
    directions = directions or [{"id": "ops", "title": "Ops", "brief": "Ledger work", "count": 2}]
    write_json(store.layout.directions, directions)
    write_json(store.layout.target, {"target": target if target is not None else sum(item["count"] for item in directions)})
    write_json(store.layout.references / "scope.json", references or {"status": "not_applicable", "reason": "test"})
    return store


@pytest.fixture
async def upstream():
    app = fake_upstream.make_app()
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        yield f"http://127.0.0.1:{port}", app
    finally:
        await runner.cleanup()
