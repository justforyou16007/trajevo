from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from conftest import ADMIN_TOKEN, free_port
from trajevo.config import EndpointConfig
from trajevo.gateway import (
    AdminError,
    Gateway,
    GatewayAdmin,
    RegistryResolver,
    assemble_openai_stream,
    detect_protocol,
)
from trajevo.storage import iter_jsonl


async def _start(upstream_url: str, resolver, api_key_env: str | None = None, token: str | None = ADMIN_TOKEN,
                 extra: dict | None = None) -> tuple[Gateway, str]:
    endpoints = {"student": EndpointConfig(upstream=upstream_url, model="m", api_key_env=api_key_env), **(extra or {})}
    gateway = Gateway(endpoints, resolver, admin_token=token)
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


def _anthropic_body(stream: bool) -> dict:
    return {"model": "m", "stream": stream, "max_tokens": 64, "system": "MODE: pass",
            "messages": [{"role": "user", "content": "go"}],
            "tools": [{"name": "write_file", "input_schema": {"type": "object"}}]}


async def test_logs_both_protocols_with_key_and_kind(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    log_path = tmp_path / "r1.jsonl"
    resolver.register("r1", log_path, "student", "rollout")
    gateway, gw = await _start(url, resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(False)) as resp:
                plain = await resp.json()
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(True)) as resp:
                raw = await resp.text()
            async with session.post(f"{gw}/r/student/r1/v1/messages", json=_anthropic_body(True)) as resp:
                assert resp.headers["Content-Type"].startswith("text/event-stream")
                await resp.text()
            async with session.post(f"{gw}/r/student/r1/v1/messages", json=_anthropic_body(False)) as resp:
                native = await resp.json()
    finally:
        await gateway.stop()
    entries = list(iter_jsonl(log_path))
    assert [e["seq"] for e in entries] == [0, 1, 2, 3]
    assert {(e["key"], e["endpoint"], e["kind"]) for e in entries} == {("r1", "student", "rollout")}
    assert entries[0]["response"]["message"] == plain["choices"][0]["message"]
    assert entries[1]["response"]["message"] == assemble_openai_stream(raw)["message"]
    streamed = entries[2]["response"]
    assert entries[2]["protocol"] == "anthropic" and streamed["finish_reason"] == "tool_use"
    tool = next(b for b in streamed["message"]["content"] if b["type"] == "tool_use")
    assert tool["input"] == {"path": "result.txt", "content": "done"}
    assert entries[3]["response"]["message"]["content"] == native["content"]


async def test_unknown_key_endpoint_or_binding_is_404(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "r1.jsonl", "student", "rollout")
    gateway, gw = await _start(url, resolver, extra={"strong": EndpointConfig(upstream=url, model="s")})
    try:
        async with aiohttp.ClientSession() as session:
            for path in ("student/nobody", "other/r1", "strong/r1"):  # strong/r1: key bound to student
                async with session.post(f"{gw}/r/{path}/v1/chat/completions", json=_body(False)) as resp:
                    assert resp.status == 404, path
    finally:
        await gateway.stop()


async def test_admin_api_requires_token_and_registers(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    gateway, gw = await _start(url, RegistryResolver())
    try:
        with pytest.raises(AdminError, match="403"):
            await GatewayAdmin(gw, "wrong").register("k", tmp_path / "k.jsonl", "student", "teacher")
        with pytest.raises(AdminError, match="empty"):
            GatewayAdmin(gw, "")
        admin = GatewayAdmin(gw, ADMIN_TOKEN)
        with pytest.raises(AdminError, match="unknown endpoint"):
            await admin.register("k", tmp_path / "k.jsonl", "nope", "teacher")
        await admin.register("k", tmp_path / "k.jsonl", "student", "teacher")
        with pytest.raises(AdminError, match="409"):
            await admin.register("k", tmp_path / "other.jsonl", "student", "teacher")
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/k/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 200
        assert await admin.drain("k")
        assert (await admin.status("k")) == {"inflight": 0, "registered": True}
        await admin.unregister("k")
        assert (await admin.status("k"))["registered"] is False
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/k/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 404
            async with session.get(f"{gw}/_admin/health") as resp:
                assert (await resp.json())["ok"]
    finally:
        await gateway.stop()
    assert [e["kind"] for e in iter_jsonl(tmp_path / "k.jsonl")] == ["teacher"]


async def test_admin_unreachable(tmp_path: Path) -> None:
    with pytest.raises(AdminError, match="unreachable"):
        await GatewayAdmin(f"http://127.0.0.1:{free_port()}", "t").register("k", tmp_path / "x", "student", "teacher")


def test_gateway_refuses_to_start_without_credentials(monkeypatch) -> None:
    monkeypatch.delenv("MISSING_KEY", raising=False)
    with pytest.raises(ValueError, match="credential env var"):
        Gateway({"student": EndpointConfig(upstream="http://x", model="m", api_key_env="MISSING_KEY")}, RegistryResolver())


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
    resolver = RegistryResolver()
    resolver.register("abc", tmp_path / "abc.jsonl", "student", "rollout")
    gateway, gw = await _start(f"http://127.0.0.1:{port}", resolver, "UPSTREAM_KEY")
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": "Bearer trajevo-placeholder"}
            async with session.post(f"{gw}/r/student/abc/v1/chat/completions", json=_body(False), headers=headers) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
        await runner.cleanup()
    assert seen["Authorization"] == "Bearer secret" and seen["x-api-key"] == "secret"
    assert (tmp_path / "abc.jsonl").exists()


def test_registry_validation(tmp_path: Path) -> None:
    resolver = RegistryResolver()
    with pytest.raises(ValueError, match="absolute"):
        resolver.register("k", Path("rel.jsonl"), "student", "rollout")
    with pytest.raises(ValueError, match="kind"):
        resolver.register("k", tmp_path / "a", "student", "nope")


def test_detect_protocol() -> None:
    assert detect_protocol("v1/chat/completions") == "openai_chat"
    assert detect_protocol("v1/messages") == "anthropic"
    assert detect_protocol("v1/messages/count_tokens") == "other"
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
    resolver.register("r1", tmp_path / "r1.jsonl", "student", "rollout")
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


async def test_inflight_tracking(tmp_path: Path) -> None:
    resolver = RegistryResolver()
    resolver.register("r1", tmp_path / "a.jsonl", "student", "rollout")
    with pytest.raises(ValueError, match="already registered"):
        resolver.register("r1", tmp_path / "b.jsonl", "student", "rollout")
    assert resolver.begin("r1", "student").path == tmp_path / "a.jsonl"
    assert resolver.inflight("r1") == 1
    resolver.end("r1")
    assert resolver.inflight("r1") == 0 and resolver.begin("unknown", "student") is None


async def test_stream_error_event_and_client_disconnect(tmp_path: Path) -> None:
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
    resolver.register("r1", tmp_path / "r1.jsonl", "student", "rollout")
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
        assert await GatewayAdmin(gw, ADMIN_TOKEN).drain("r1", timeout_s=10)
    finally:
        await gateway.stop()
        await runner.cleanup()
    first, second = list(iter_jsonl(tmp_path / "r1.jsonl"))
    assert first["response"]["error"] == {"message": "engine died"}
    assert second["client_disconnected"] is True


async def test_only_model_paths_are_forwarded_and_models_are_pinned(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    log_path = tmp_path / "r1.jsonl"
    resolver.register("r1", log_path, "student", "rollout", "fake-student")
    gateway, gw = await _start(url, resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/r1/key/generate", json={"models": ["*"]}) as resp:
                assert resp.status == 403  # proxy admin routes never see the injected credential
            async with session.get(f"{gw}/r/student/r1/v1/models") as resp:
                assert resp.status == 403
            other = {**_body(False), "model": "fake-strong"}  # e.g. a small/fast or sub-agent alias
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=other) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
    blocked, listed, pinned = list(iter_jsonl(log_path))
    assert blocked["protocol"] == "blocked" and blocked["status"] == 403 and blocked["path"] == "key/generate"
    assert listed["protocol"] == "blocked" and listed["method"] == "GET"  # logged, not silently dropped
    assert pinned["request"]["model"] == "fake-student" and pinned["requested_model"] == "fake-strong"


async def test_late_records_never_recreate_a_deleted_rollout(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    resolver = RegistryResolver()
    log_path = tmp_path / "gone" / "gateway.jsonl"
    resolver.register("r1", log_path, "student", "rollout")
    gateway, gw = await _start(url, resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/student/r1/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
    assert not (tmp_path / "gone").exists()  # registered directly (no admin call): nothing was created


async def test_head_probes_are_answered_locally(upstream, tmp_path: Path) -> None:
    url, app = upstream
    resolver = RegistryResolver()
    log_path = tmp_path / "r1.jsonl"
    resolver.register("r1", log_path, "student", "rollout")
    gateway, gw = await _start(url, resolver)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.head(f"{gw}/r/student/r1/api/hello") as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
    (entry,) = list(iter_jsonl(log_path))
    assert entry["protocol"] == "probe" and entry["status"] == 200
