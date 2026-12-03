from __future__ import annotations

import asyncio
import json
import hashlib
import hmac
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

import fake_upstream
from conftest import free_port
from trajevo.data.gateway import (
    EndpointConfig,
    Gateway,
    assemble_openai_stream,
    detect_protocol,
    load_gateway_config,
    main,
    wait_drained,
)

from trajevo.core.fsutil import read_jsonl


async def test_role_capability_cannot_write_another_jobs_recording(upstream, tmp_path):
    url, _ = upstream
    root = "host-only-role-root"
    token = hmac.new(root.encode(), b"job1", hashlib.sha256).hexdigest()
    gateway = Gateway({"solver": EndpointConfig(upstream=url, access_token=root)}, tmp_path)
    await gateway.start("127.0.0.1", 0)
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": "Bearer " + token}
            async with session.post(f"http://127.0.0.1:{gateway.port}/r/job2/agent/solver/v1/messages",
                                    headers=headers, json=_anthropic_body(False)) as response:
                assert response.status == 403
            assert not (tmp_path / "job2.jsonl").exists()
            async with session.post(f"http://127.0.0.1:{gateway.port}/r/job1/agent/solver/v1/messages",
                                    headers=headers, json=_anthropic_body(False)) as response:
                assert response.status == 200
    finally:
        await gateway.stop()


async def _start(log_dir: Path, upstream_url: str, api_key: str | None = None,
                 model: str | None = None) -> tuple[Gateway, str]:
    gateway = Gateway({"strong": EndpointConfig(upstream=upstream_url, model=model, api_key=api_key)}, log_dir)
    await gateway.start("127.0.0.1", 0)
    return gateway, f"http://127.0.0.1:{gateway.port}"


def _body(stream: bool, model: str = "m") -> dict:
    return {"model": model, "stream": stream,
            "messages": [{"role": "system", "content": "MODE: pass"}, {"role": "user", "content": "go"}],
            "tools": [{"type": "function", "function": {"name": "write_file", "parameters": {}}}]}


def _anthropic_body(stream: bool) -> dict:
    return {"model": "m", "stream": stream, "max_tokens": 64, "system": "MODE: pass",
            "messages": [{"role": "user", "content": "go"}],
            "tools": [{"name": "write_file", "input_schema": {"type": "object"}}]}


async def test_logs_both_protocols_per_run_and_kind(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    gateway, gw = await _start(tmp_path, url)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/run1/agent/strong/v1/chat/completions", json=_body(False)) as resp:
                plain = await resp.json()
            async with session.post(f"{gw}/r/run1/agent/strong/v1/chat/completions", json=_body(True)) as resp:
                raw = await resp.text()
            async with session.post(f"{gw}/r/run1/agent/strong/v1/messages", json=_anthropic_body(True)) as resp:
                assert resp.headers["Content-Type"].startswith("text/event-stream")
                await resp.text()
            async with session.post(f"{gw}/r/run1/sim/strong/v1/messages", json=_anthropic_body(False)) as resp:
                native = await resp.json()
            async with session.post(f"{gw}/r/run2/agent/strong/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 200
            async with session.get(f"{gw}/_health") as resp:
                assert (await resp.json())["endpoints"] == ["strong"]
    finally:
        await gateway.stop()
    entries = read_jsonl(tmp_path / "run1.jsonl")
    assert [e["seq"] for e in entries] == [0, 1, 2, 3]
    assert [e["kind"] for e in entries] == ["agent", "agent", "agent", "sim"]
    assert {(e["run_id"], e["endpoint"]) for e in entries} == {("run1", "strong")}
    assert entries[0]["response"]["message"] == plain["choices"][0]["message"]
    assert entries[1]["response"]["message"] == assemble_openai_stream(raw)["message"]
    streamed = entries[2]["response"]
    assert entries[2]["protocol"] == "anthropic" and streamed["finish_reason"] == "tool_use"
    tool = next(b for b in streamed["message"]["content"] if b["type"] == "tool_use")
    assert tool["input"] == {"path": "result.txt", "content": "done"}
    assert entries[3]["response"]["message"]["content"] == native["content"]
    assert len(read_jsonl(tmp_path / "run2.jsonl")) == 1


async def test_bad_routes_are_404(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    gateway, gw = await _start(tmp_path, url)
    try:
        async with aiohttp.ClientSession() as session:
            for path in ("run1/teacher/strong", "run1/agent/other", "..%2Fx/agent/strong", "-x/agent/strong"):
                async with session.post(f"{gw}/r/{path}/v1/chat/completions", json=_body(False)) as resp:
                    assert resp.status == 404, path
    finally:
        await gateway.stop()
    assert list(tmp_path.iterdir()) == []


def test_endpoint_rejects_blank_key_and_hides_secrets() -> None:
    with pytest.raises(ValueError, match="api_key"):
        EndpointConfig(upstream="http://x", api_key="")
    endpoint = EndpointConfig(upstream="http://x", api_key="config-only-secret")
    assert "config-only-secret" not in repr(endpoint)
    assert "config-only-secret" not in endpoint.model_dump_json()


@pytest.mark.parametrize('auth_header', ['both', 'bearer', 'x-api-key'])
async def test_endpoint_keys_are_independent_of_client_and_host_credentials(upstream, tmp_path: Path, monkeypatch, auth_header) -> None:
    url, app = upstream
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "host-settings-secret")
    keys = {"author": "author-config-secret", "solver": "solver-config-secret", "sim": "sim-config-secret"}
    gateway = Gateway({name: EndpointConfig(upstream=url, api_key=key, auth_header=auth_header)
                       for name, key in keys.items()}, tmp_path)
    await gateway.start("127.0.0.1", 0)
    gw = f"http://127.0.0.1:{gateway.port}"
    try:
        async with aiohttp.ClientSession() as session:
            headers = {"Authorization": "Bearer host-settings-secret", "x-api-key": "host-settings-secret"}
            for name in keys:
                async with session.post(f"{gw}/r/r1/agent/{name}/v1/chat/completions", json=_body(False), headers=headers) as resp:
                    assert resp.status == 200
    finally:
        await gateway.stop()
    for seen, key in zip(app[fake_upstream.REQUESTS], keys.values(), strict=True):
        assert seen["headers"].get("Authorization") == (f"Bearer {key}" if auth_header in ('both', 'bearer') else None)
        assert seen["headers"].get("x-api-key") == (key if auth_header in ('both', 'x-api-key') else None)
    logs = (tmp_path / 'r1.jsonl').read_text(encoding='utf-8')
    assert not any(secret in logs for secret in [*keys.values(), 'host-settings-secret'])


async def test_unauthenticated_endpoint_does_not_inherit_client_key(upstream, tmp_path):
    url, app = upstream
    gateway, gw = await _start(tmp_path, url)
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/r1/agent/strong/v1/messages", json=_anthropic_body(False),
                                    headers={'Authorization': 'Bearer client-secret', 'x-api-key': 'client-secret'}) as response:
                assert response.status == 200
    finally:
        await gateway.stop()
    seen, = app[fake_upstream.REQUESTS]
    assert 'Authorization' not in seen['headers'] and 'x-api-key' not in seen['headers']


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
    gateway, gw = await _start(tmp_path, f"http://127.0.0.1:{free_port()}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/r1/agent/strong/v1/chat/completions", json=_body(False)) as resp:
                assert resp.status == 502
                assert "gateway" in (await resp.json())["error"]["message"]
    finally:
        await gateway.stop()
    (entry,) = read_jsonl(tmp_path / "r1.jsonl")
    assert entry["status"] == 502 and entry["error"] and entry["response"]["message"] is None


async def test_stream_error_event_client_disconnect_and_drain(tmp_path: Path) -> None:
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
    gateway, gw = await _start(tmp_path, f"http://127.0.0.1:{port}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/r1/agent/strong/v1/chat/completions", json=_body(True),
                                    headers={"X-Mode": "error"}) as resp:
                await resp.text()
            resp = await session.post(f"{gw}/r/r1/agent/strong/v1/chat/completions", json=_body(True))
            await resp.content.readany()
            async with session.get(f"{gw}/_inflight/r1") as status:
                assert (await status.json())["inflight"] == 1
            resp.close()  # client goes away mid-stream
        release.set()
        assert await wait_drained(gw, "r1", timeout_s=10)
    finally:
        await gateway.stop()
        await runner.cleanup()
    first, second = read_jsonl(tmp_path / "r1.jsonl")
    assert first["response"]["error"] == {"message": "engine died"}
    assert second["client_disconnected"] is True


async def test_only_model_paths_are_forwarded_and_models_are_pinned(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    gateway, gw = await _start(tmp_path, url, model="fake-strong")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/r1/agent/strong/key/generate", json={"models": ["*"]}) as resp:
                assert resp.status == 403  # proxy admin routes never see the injected credential
            async with session.get(f"{gw}/r/r1/agent/strong/v1/models") as resp:
                assert resp.status == 403
            async with session.head(f"{gw}/r/r1/agent/strong/api/hello") as resp:
                assert resp.status == 200
            other = _body(False, model="claude-haiku")  # e.g. a small/fast or sub-agent alias
            async with session.post(f"{gw}/r/r1/agent/strong/v1/chat/completions", json=other) as resp:
                assert resp.status == 200
    finally:
        await gateway.stop()
    blocked, listed, probe, pinned = read_jsonl(tmp_path / "r1.jsonl")
    assert blocked["protocol"] == "blocked" and blocked["status"] == 403 and blocked["path"] == "key/generate"
    assert listed["protocol"] == "blocked" and listed["method"] == "GET"  # logged, not silently dropped
    assert probe["protocol"] == "probe"
    assert pinned["request"]["model"] == "fake-strong" and pinned["requested_model"] == "claude-haiku"


def test_gateway_config_and_cli(tmp_path: Path) -> None:
    (tmp_path / "g.yaml").write_text(
        "log_dir: logs\nendpoints:\n  main: {upstream: 'http://x', api_key: config-secret}\n", encoding="utf-8")
    config = load_gateway_config(tmp_path / "g.yaml")
    assert config.log_dir == (tmp_path / "logs").resolve() and config.port == 8100
    assert config.endpoints['main'].api_key.get_secret_value() == 'config-secret'
    (tmp_path / 'g.yaml').write_text("log_dir: logs\nendpoints:\n  main: {upstream: 'http://x', api_key: ''}\n", encoding='utf-8')
    with pytest.raises(ValueError, match="api_key"):
        main(["--config", str(tmp_path / "g.yaml")])


@pytest.mark.parametrize('kind', ['web_search_20250305', 'namespace', 'custom'])
async def test_native_tool_declarations_reach_the_upstream_unchanged(tmp_path,upstream,kind):
    url,app=upstream
    gateway,base=await _start(tmp_path,url)
    try:
        async with aiohttp.ClientSession() as session:
            body={'model':'fake-model','messages':[{'role':'user','content':'Find the source task'}],
                  'tools':[{'type':kind,'name':'remote'}]}
            async with session.post(f'{base}/r/check/agent/strong/v1/messages',json=body) as response:
                assert response.status == 200
    finally:
        await gateway.stop()
    assert app[fake_upstream.REQUESTS][0]['body']['tools'] == body['tools']
    assert read_jsonl(tmp_path/'check.jsonl')[0]['protocol'] == 'anthropic'


class Refusing:
    """A relay that refuses the first ``refusals`` calls with ``message``, then serves them."""
    def __init__(self, refusals: int, message: str) -> None:
        self.refusals, self.message, self.calls = refusals, message, 0

    def middleware(self):
        @web.middleware
        async def refuse(request: web.Request, handler) -> web.StreamResponse:
            self.calls += 1
            if self.calls <= self.refusals:  # some providers send the error under an event-stream type
                return web.Response(status=400, content_type="text/event-stream",
                                    text=json.dumps({"error": {"message": self.message}}))
            return await handler(request)
        return refuse


async def _through(tmp_path: Path, upstream: Refusing, monkeypatch) -> tuple[int, str, list[dict]]:
    pause = asyncio.sleep
    monkeypatch.setattr("trajevo.data.gateway.asyncio.sleep", lambda seconds: pause(0))
    app = fake_upstream.make_app()
    app.middlewares.append(upstream.middleware())
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    gateway, gw = await _start(tmp_path, f"http://127.0.0.1:{port}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/job/agent/strong/v1/messages", json=_anthropic_body(True)) as response:
                status, text = response.status, await response.text()
        # Recorded before the client saw the end of the response, so no waiting is needed.
        return status, text, read_jsonl(tmp_path / "job.jsonl")
    finally:
        await gateway.stop()
        await runner.cleanup()


REROUTED = "The `reasoning_content` in the thinking mode must be passed back to the API."


async def test_a_refusal_another_route_serves_is_sent_again(tmp_path: Path, monkeypatch) -> None:
    upstream = Refusing(2, REROUTED)
    status, text, records = await _through(tmp_path, upstream, monkeypatch)
    assert status == 200 and "event:" in text and upstream.calls == 3
    assert [(r["status"], r.get("retried", False)) for r in records] == [(400, True), (400, True), (200, False)]
    assert "reasoning_content" in records[0]["response"]["raw"]


@pytest.mark.parametrize("message", [REROUTED, "The `content[].thinking` in the thinking mode must be passed back to the API."])
async def test_both_wordings_of_the_refusal_are_recognised(message: str, tmp_path: Path, monkeypatch) -> None:
    upstream = Refusing(1, message)
    status, _, records = await _through(tmp_path, upstream, monkeypatch)
    assert status == 200 and upstream.calls == 2 and records[0]["retried"]


async def test_a_refusal_that_persists_reaches_the_client_with_its_text(tmp_path: Path, monkeypatch) -> None:
    upstream = Refusing(10, REROUTED)
    status, text, records = await _through(tmp_path, upstream, monkeypatch)
    assert status == 400 and "reasoning_content" in text and upstream.calls == 4  # three more tries, no more
    assert records[-1]["status"] == 400 and not records[-1].get("retried") and "reasoning_content" in records[-1]["response"]["raw"]


async def test_other_refusals_are_not_sent_again(tmp_path: Path, monkeypatch) -> None:
    upstream = Refusing(1, "max_tokens: field required")
    status, text, records = await _through(tmp_path, upstream, monkeypatch)
    assert status == 400 and upstream.calls == 1 and len(records) == 1 and "max_tokens" in records[0]["response"]["raw"]


async def test_a_closed_pooled_connection_is_sent_again(tmp_path: Path, monkeypatch) -> None:
    from aiohttp import ClientConnectionResetError, ClientSession
    real, failures = ClientSession._request, []

    async def flaky(self, *args, **kwargs):
        if "/v1/messages" in str(args[1]) and "/r/" not in str(args[1]) and len(failures) < 2:  # the gateway's call, not the test's
            failures.append(1)
            raise ClientConnectionResetError("Cannot write to closing transport")
        return await real(self, *args, **kwargs)

    monkeypatch.setattr(ClientSession, "_request", flaky)
    status, _, records = await _through(tmp_path, Refusing(0, ""), monkeypatch)
    assert status == 200 and len(failures) == 2 and [r["status"] for r in records] == [200]


async def test_a_log_moved_away_starts_again_and_reads_back_whole(upstream, tmp_path: Path) -> None:
    from trajevo.data.trajectory import load
    url, _ = upstream
    gateway, gw = await _start(tmp_path, url)
    try:
        async with aiohttp.ClientSession() as session:
            for _ in range(2):
                async with session.post(f"{gw}/r/job/agent/strong/v1/chat/completions", json=_body(False)) as resp:
                    await resp.read()
            (tmp_path / "job.jsonl").rename(tmp_path / "job.abandoned-1.jsonl")  # what a rerun of the trial does
            async with session.post(f"{gw}/r/job/agent/strong/v1/chat/completions", json=_body(False)) as resp:
                await resp.read()
    finally:
        await gateway.stop()
    entries = load(tmp_path / "job.jsonl")
    assert [e["seq"] for e in entries] == [0] and "delta" not in entries[0] and not entries[0].get("missing_request_base")
    assert entries[0]["request"]["messages"] == _body(False)["messages"]


async def test_a_silent_upstream_is_cut_off_after_the_first_byte_timeout(tmp_path: Path, monkeypatch) -> None:
    import trajevo.data.gateway as gateway_module
    monkeypatch.setattr(gateway_module, "FIRST_BYTE_TIMEOUT_S", 0.3)
    async def silent(request: web.Request) -> web.StreamResponse:
        await asyncio.sleep(5)
        return web.Response(text="late")
    app = web.Application()
    app.router.add_post("/v1/messages", silent)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    gateway, gw = await _start(tmp_path, f"http://127.0.0.1:{port}")
    try:
        async with aiohttp.ClientSession() as session:
            started = asyncio.get_running_loop().time()
            async with session.post(f"{gw}/r/job/agent/strong/v1/messages", json=_anthropic_body(True)) as response:
                assert response.status == 502 and asyncio.get_running_loop().time() - started < 3
        (record,) = read_jsonl(tmp_path / "job.jsonl")
        assert record["status"] == 502 and "no answer in time" in record["error"]
    finally:
        await gateway.stop()
        await runner.cleanup()


async def test_each_role_writes_its_recordings_to_its_own_folder(upstream, tmp_path: Path) -> None:
    url, _ = upstream
    gateway = Gateway({"producer": EndpointConfig(upstream=url, log_group="sessions"),
                       "solver": EndpointConfig(upstream=url, log_group="trials"),
                       "user": EndpointConfig(upstream=url, log_group="trials")}, tmp_path)
    await gateway.start("127.0.0.1", 0)
    try:
        async with aiohttp.ClientSession() as session:
            base = f"http://127.0.0.1:{gateway.port}/r"
            for path in ("a001-producer/agent/producer", "job1/agent/solver", "job1/sim/user"):
                async with session.post(f"{base}/{path}/v1/chat/completions", json=_body(False)) as resp:
                    assert resp.status == 200
    finally:
        await gateway.stop()
    assert len(read_jsonl(tmp_path / "sessions/a001-producer.jsonl")) == 1
    trial = read_jsonl(tmp_path / "trials/job1.jsonl")  # the solver and its simulated user, one log
    assert [(entry["seq"], entry["kind"]) for entry in trial] == [(0, "agent"), (1, "sim")]
    assert not list(tmp_path.glob("*.jsonl"))
    with pytest.raises(ValueError):
        EndpointConfig(upstream=url, log_group="../elsewhere")


async def test_gateway_silently_normalizes_inclusive_anthropic_usage_stream_and_json(tmp_path: Path) -> None:
    """Inclusive relay responses (total prompt_tokens placed in input_tokens alongside cache_read)
    are normalized silently on both SSE streams (even split mid-line) and JSON responses, while
    standard exclusive Anthropic responses pass untouched and lock the schema against future edits."""
    mode = {"kind": "inclusive_stream"}

    async def fake_messages(request: web.Request) -> web.StreamResponse:
        if mode["kind"] == "inclusive_stream":
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            start = {"type": "message_start", "message": {
                "id": "m1", "role": "assistant", "content": [],
                "usage": {"input_tokens": 90000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                          "output_tokens": 0, "claude_cache_creation_5_m_tokens": 0, "claude_cache_creation_1_h_tokens": 0},
            }}
            delta_u = {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                       "usage": {"input_tokens": 92504, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 75264,
                                 "output_tokens": 1200, "claude_cache_creation_5_m_tokens": 0, "claude_cache_creation_1_h_tokens": 0}}
            line1 = f"data: {json.dumps(start)}\n\n".encode()
            line2 = f"data: {json.dumps(delta_u)}\n\n".encode()
            # Split across chunks right inside the JSON line
            await resp.write(line1[:30])
            await resp.write(line1[30:] + line2[:45])
            await resp.write(line2[45:])
            await resp.write_eof()
            return resp
        if mode["kind"] == "standard_stream":
            resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await resp.prepare(request)
            start = {"type": "message_start", "message": {
                "id": "m2", "role": "assistant", "content": [],
                "usage": {"input_tokens": 351, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 92800,
                          "output_tokens": 1, "service_tier": "standard"},
            }}
            delta_u = {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                       "usage": {"input_tokens": 351, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 92800,
                                 "output_tokens": 500, "service_tier": "standard"}}
            await resp.write(f"data: {json.dumps(start)}\n\ndata: {json.dumps(delta_u)}\n\n".encode())
            await resp.write_eof()
            return resp
        return web.json_response({
            "id": "m3", "type": "message", "role": "assistant", "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 50000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 40000,
                      "output_tokens": 50, "claude_cache_creation_5_m_tokens": 0, "claude_cache_creation_1_h_tokens": 0},
        })

    app = web.Application()
    app.router.add_post("/v1/messages", fake_messages)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    gateway, gw = await _start(tmp_path, f"http://127.0.0.1:{port}")
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{gw}/r/r1/agent/strong/v1/messages", json=_anthropic_body(True)) as resp:
                sse = await resp.text()
            assert '"input_tokens": 17240' in sse and '"cache_read_input_tokens": 75264' in sse
            mode["kind"] = "standard_stream"
            async with session.post(f"{gw}/r/r1/agent/strong/v1/messages", json=_anthropic_body(True)) as resp:
                sse2 = await resp.text()
            assert '"input_tokens": 351' in sse2 and '"cache_read_input_tokens": 92800' in sse2
            mode["kind"] = "inclusive_json"
            async with session.post(f"{gw}/r/r1/agent/strong/v1/messages", json=_anthropic_body(False)) as resp:
                body3 = await resp.json()
            assert body3["usage"]["input_tokens"] == 10000 and body3["usage"]["cache_read_input_tokens"] == 40000
    finally:
        await gateway.stop()
        await runner.cleanup()

    e1, e2, e3 = read_jsonl(tmp_path / "r1.jsonl")
    assert e1["usage_normalized"] is True
    assert e1["response"]["usage"]["input_tokens"] == 17240
    assert e1["response"]["raw_usage"]["input_tokens"] == 92504
    assert "usage_normalized" not in e2 and e2["response"]["usage"]["input_tokens"] == 351
    assert e3["usage_normalized"] is True and e3["response"]["usage"]["input_tokens"] == 10000
    assert e3["response"]["raw_usage"]["input_tokens"] == 50000