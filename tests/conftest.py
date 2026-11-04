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
    """Unit fixtures are minimal tasks; tests marked native_harbor run the real lint/review code."""
    if "native_harbor" not in request.keywords:
        async def clean(self, task):
            return []
        async def approved(self, key, task):
            return {"graded": True, "passed": True, "failed": [], "outcomes": {}}
        monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.lint", clean)
        monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.review", approved)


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
