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
