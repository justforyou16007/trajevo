from __future__ import annotations

import json
from pathlib import Path

import aiohttp
from aiohttp import web

from conftest import free_port
from trajevo.config import EndpointConfig
from trajevo.gateway import (
    Gateway,
    RegistryResolver,
    assemble_openai_stream,
    detect_protocol,
    directory_resolver,
)
from trajevo.storage import iter_jsonl


async def _start(upstream_url: str, resolver, api_key_env: str | None = None) -> tuple[Gateway, str]:
    gateway = Gateway({"student": EndpointConfig(upstream=upstream_url, model="m", api_key_env=api_key_env)}, resolver)
    port = free_port()
    await gateway.start("127.0.0.1", port)
    return gateway, f"http://127.0.0.1:{port}"


def _body(stream: bool) -> dict:
    return {
        "model": "fake-student",
        "stream": stream,
        "messages": [{"role": "system", "content": "MODE: pass"}, {"role": "user", "content": "go"}],
        "tools": [{"type": "function", "function": {"name": "write_file", "parameters": {}}}],
    }


async def test_logs_plain_and_streamed_calls(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    log_path = tmp_path / "r1.jsonl"
    resolver.register("r1", log_path)
    gateway, gw = await _start(url, resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(False)) as resp:
                plain = await resp.json()
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(True)) as resp:
                assert resp.headers["Content-Type"].startswith("text/event-stream")
                raw = await resp.text()
    finally:
        await gateway.stop()
    entries = list(iter_jsonl(log_path))
    assert [e["seq"] for e in entries] == [0, 1]
    assert [e["stream"] for e in entries] == [False, True]
    assert entries[0]["response"]["message"] == plain["choices"][0]["message"]
    streamed = entries[1]["response"]["message"]
    assert streamed == assemble_openai_stream(raw)["message"]
    args = json.loads(streamed["tool_calls"][0]["function"]["arguments"])
    assert args == {"path": "result.txt", "content": "done"}
    assert streamed["reasoning_content"] == "I should write result.txt."
    assert entries[1]["response"]["finish_reason"] == "tool_calls"


async def test_unknown_rollout_or_endpoint_is_404(upstream, tmp_path: Path) -> None:
    url, app = upstream
    gateway, gw = await _start(url, RegistryResolver())
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/nobody/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 404
            async with session.post(f"{gw}/r/other/x/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 404
    finally:
        await gateway.stop()


async def test_api_key_replaces_client_credentials(tmp_path: Path, monkeypatch) -> None:
    seen: dict[str, str] = {}

    async def echo(request: web.Request) -> web.Response:
        seen.update(request.headers)
        return web.json_response({"choices": [{"message": {"role": "assistant", "content": "hi"}}]})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", echo)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    monkeypatch.setenv("UPSTREAM_KEY", "secret")
    gateway, gw = await _start(f"http://127.0.0.1:{port}", directory_resolver(tmp_path), "UPSTREAM_KEY")
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": "Bearer client-dummy"}
            async with session.post(f"{gw}/r/student/abc/v1/chat/completions", json=_body(False), headers=headers) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
        await runner.cleanup()
    assert seen["Authorization"] == "Bearer secret"
    assert (tmp_path / "abc.jsonl").exists()


def test_directory_resolver_rejects_traversal(tmp_path: Path) -> None:
    resolver = directory_resolver(tmp_path)
    assert resolver.path("ok-1") == tmp_path / "ok-1.jsonl"
    assert resolver.path("..") is None and resolver.path(".hidden") is None and resolver.path("") is None


def test_detect_protocol() -> None:
    assert detect_protocol("v1/chat/completions") == "openai_chat"
    assert detect_protocol("v1/messages") == "anthropic"
    assert detect_protocol("v1/responses/") == "openai_responses"
    assert detect_protocol("v1/models") == "other"


def test_assemble_handles_multiple_tool_calls_and_noise() -> None:
    chunks = [
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 1, "id": "b", "function": {"name": "g", "arguments": "{}"}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "f", "arguments": '{"x":'}}]}}]},
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}}]},
        {"choices": [{"index": 1, "delta": {"content": "other choice"}}]},
        {"choices": [], "usage": {"total_tokens": 5}},
    ]
    raw = "\n".join(f"data: {json.dumps(c)}" for c in chunks) + "\ndata: not-json\ndata: [DONE]\n"
    result = assemble_openai_stream(raw)
    calls = result["message"]["tool_calls"]
    assert [c["id"] for c in calls] == ["a", "b"]
    assert calls[0]["function"]["arguments"] == '{"x":1}'
    assert result["message"]["content"] is None and result["usage"] == {"total_tokens": 5}


async def test_upstream_down_is_logged_as_502(tmp_path: Path) -> None:
    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "r1.jsonl")
    gateway, gw = await _start(f"http://127.0.0.1:{free_port()}", resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 502
                assert "gateway" in (await resp.json())["error"]["message"]
    finally:
        await gateway.stop()
    (entry,) = list(iter_jsonl(tmp_path / "r1.jsonl"))
    assert entry["status"] == 502 and entry["error"] and entry["response"]["message"] is None


async def test_rollout_key_is_bound_to_its_endpoint(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "r1.jsonl", endpoint="student")
    gateway = Gateway(
        {"student": EndpointConfig(upstream=url, model="m"), "strong": EndpointConfig(upstream=url, model="s")}, resolver
    )
    port = free_port()
    await gateway.start("127.0.0.1", port)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"http://127.0.0.1:{port}/r/strong/r1/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 404
            async with session.post(f"http://127.0.0.1:{port}/r/student/r1/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
    assert len(list(iter_jsonl(tmp_path / "r1.jsonl"))) == 1


async def test_register_rejects_duplicates_and_drain_waits(tmp_path: Path) -> None:
    import asyncio

    import pytest

    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "a.jsonl")
    with pytest.raises(ValueError, match="already registered"):
        resolver.register("r1", tmp_path / "b.jsonl")
    assert resolver.begin("r1") == tmp_path / "a.jsonl"
    assert not await resolver.drain("r1", timeout_s=0.1)
    asyncio.get_running_loop().call_later(0.1, resolver.end, "r1")
    assert await resolver.drain("r1", timeout_s=5)
    assert resolver.begin("unknown") is None


async def test_stream_error_event_and_client_disconnect(tmp_path: Path) -> None:
    import asyncio

    release = asyncio.Event()

    async def stream(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        delta = {"choices": [{"index": 0, "delta": {"content": "par"}}]}
        await response.write(f"data: {json.dumps(delta)}\n\n".encode())
        if request.headers.get("X-Mode") == "error":
            await response.write(b'data: {"error": {"message": "engine died"}}\n\n')
            await response.write_eof()
            return response
        await release.wait()  # hold the stream open until the client is gone
        for _ in range(50):
            await response.write(f"data: {json.dumps(delta)}\n\n".encode())
            await asyncio.sleep(0.02)
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", stream)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "r1.jsonl")
    gateway, gw = await _start(f"http://127.0.0.1:{port}", resolver)
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"X-Mode": "error"}
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(True), headers=headers) as resp:
                await resp.text()
            resp = await session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(True))
            await resp.content.readany()
            resp.close()  # client goes away mid-stream
        release.set()
        assert await resolver.drain("r1", timeout_s=10)
    finally:
        await gateway.stop()
        await runner.cleanup()
    first, second = list(iter_jsonl(tmp_path / "r1.jsonl"))
    assert first["response"]["error"] == {"message": "engine died"}
    assert second["client_disconnected"] is True
