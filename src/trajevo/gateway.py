"""Logging reverse proxy between rollout CLIs and the model server.

Clients use ``{gateway}/r/{endpoint}/{rollout_key}/...``; the rest of the path is forwarded
to the endpoint's upstream. Every POST is appended to that rollout's ``gateway.jsonl`` with
the full request and the assistant message (streams are reassembled). Upstream errors and
client disconnects are logged too, so infrastructure failures can be told apart from agent
failures.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from trajevo.config import EndpointConfig

log = logging.getLogger(__name__)

_DROP_REQUEST_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "accept-encoding",
}


def detect_protocol(tail: str) -> str:
    tail = tail.rstrip("/")
    if tail.endswith("chat/completions"):
        return "openai_chat"
    if tail.endswith("messages"):
        return "anthropic"
    if tail.endswith("responses"):
        return "openai_responses"
    return "other"


def _iter_sse_data(raw: str) -> list[dict[str, Any]]:
    events = []
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            events.append(json.loads(payload))
        except json.JSONDecodeError:
            log.debug("skipping non-JSON SSE line: %.80s", payload)
    return events


def assemble_openai_stream(raw: str) -> dict[str, Any]:
    """Merge chat-completion chunks (choice 0) into one assistant message.

    An ``{"error": ...}`` event (vLLM reports mid-stream failures this way on HTTP 200) is
    returned under ``error``.
    """
    content: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finish_reason = None
    usage = None
    error = None
    for event in _iter_sse_data(raw):
        if event.get("error") is not None:
            error = event["error"]
        usage = event.get("usage") or usage
        for choice in event.get("choices") or []:
            if choice.get("index", 0) != 0:
                continue
            finish_reason = choice.get("finish_reason") or finish_reason
            delta = choice.get("delta") or {}
            if delta.get("content"):
                content.append(delta["content"])
            piece = delta.get("reasoning_content") or delta.get("reasoning")
            if piece:
                reasoning.append(piece)
            for tc in delta.get("tool_calls") or []:
                slot = calls.setdefault(
                    tc.get("index", 0),
                    {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                )
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
    message: dict[str, Any] = {"role": "assistant", "content": "".join(content) or None}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = [calls[i] for i in sorted(calls)]
    result: dict[str, Any] = {"message": message, "finish_reason": finish_reason, "usage": usage}
    if error is not None:
        result["error"] = error
    return result


def response_record(protocol: str, streamed: bool, text: str) -> dict[str, Any]:
    if protocol == "openai_chat":
        if streamed:
            return assemble_openai_stream(text)
        try:
            body = json.loads(text)
            choice = body["choices"][0]
            return {
                "message": choice["message"],
                "finish_reason": choice.get("finish_reason"),
                "usage": body.get("usage"),
            }
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            return {"message": None, "raw": text[:2000]}
    # Anthropic / Responses / other: keep raw until Phase 0 shows a converter is needed.
    return {"message": None, "raw": text}


class Resolver:
    """Maps a rollout key to its log file and tracks requests in flight for that key."""

    def __init__(self) -> None:
        self._inflight: dict[str, int] = {}

    def path(self, rollout: str) -> Path | None:
        raise NotImplementedError

    def allows(self, rollout: str, endpoint: str) -> bool:
        return True

    def begin(self, rollout: str, endpoint: str | None = None) -> Path | None:
        path = self.path(rollout)
        if path is not None and endpoint is not None and not self.allows(rollout, endpoint):
            return None
        if path is not None:
            self._inflight[rollout] = self._inflight.get(rollout, 0) + 1
        return path

    def end(self, rollout: str) -> None:
        remaining = self._inflight.get(rollout, 0) - 1
        if remaining > 0:
            self._inflight[rollout] = remaining
        else:
            self._inflight.pop(rollout, None)

    async def drain(self, rollout: str, timeout_s: float = 30) -> bool:
        """Wait until no request of ``rollout`` is in flight (its log is then complete)."""
        deadline = time.monotonic() + timeout_s
        while self._inflight.get(rollout):
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True


class DirectoryResolver(Resolver):
    """Standalone mode (Phase 0): any rollout key logs to ``log_dir/<key>.jsonl``."""

    def __init__(self, log_dir: Path) -> None:
        super().__init__()
        self._log_dir = log_dir

    def path(self, rollout: str) -> Path | None:
        if not rollout or "/" in rollout or "\\" in rollout or rollout.startswith("."):
            return None
        return self._log_dir / f"{rollout}.jsonl"


class RegistryResolver(Resolver):
    """Pipeline mode: only registered rollouts are accepted."""

    def __init__(self) -> None:
        super().__init__()
        self._paths: dict[str, Path] = {}
        self._endpoints: dict[str, str] = {}

    def register(self, rollout: str, path: Path, endpoint: str | None = None) -> None:
        """``endpoint`` binds the key: a student cannot route its calls to another model."""
        if rollout in self._paths:
            raise ValueError(f"rollout key {rollout!r} is already registered")
        self._paths[rollout] = path
        if endpoint is not None:
            self._endpoints[rollout] = endpoint

    def unregister(self, rollout: str) -> None:
        self._paths.pop(rollout, None)
        self._endpoints.pop(rollout, None)

    def allows(self, rollout: str, endpoint: str) -> bool:
        return self._endpoints.get(rollout, endpoint) == endpoint

    def path(self, rollout: str) -> Path | None:
        return self._paths.get(rollout)


def directory_resolver(log_dir: Path) -> DirectoryResolver:
    return DirectoryResolver(log_dir)


def _append_line(path: Path, line: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


class Gateway:
    def __init__(
        self, endpoints: Mapping[str, EndpointConfig], resolver: Resolver, read_timeout_s: float = 600
    ) -> None:
        self._endpoints = dict(endpoints)
        self._resolver = resolver
        self._read_timeout_s = read_timeout_s
        self._locks: dict[Path, asyncio.Lock] = {}
        self._seq: dict[Path, int] = {}
        self._session: ClientSession | None = None
        self._runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024 * 1024)
        app.router.add_route("*", "/r/{endpoint}/{rollout}/{tail:.*}", self._handle)
        app.on_startup.append(self._open_session)
        app.on_cleanup.append(self._close_session)
        return app

    async def _open_session(self, _app: web.Application) -> None:
        timeout = ClientTimeout(total=None, sock_connect=30, sock_read=self._read_timeout_s)
        self._session = ClientSession(timeout=timeout)

    async def _close_session(self, _app: web.Application) -> None:
        if self._session is not None:
            await self._session.close()

    async def start(self, host: str, port: int) -> None:
        self._runner = web.AppRunner(self.app())
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()
        log.info("gateway listening on %s:%d", host, port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _append(self, path: Path, record: dict[str, Any]) -> None:
        lock = self._locks.setdefault(path, asyncio.Lock())
        async with lock:
            if path not in self._seq:
                self._seq[path] = await asyncio.to_thread(_count_lines, path)
            line = json.dumps({"seq": self._seq[path], **record}, ensure_ascii=False) + "\n"
            self._seq[path] += 1
            await asyncio.to_thread(_append_line, path, line)

    def _upstream_headers(self, request: web.Request, endpoint: EndpointConfig) -> dict[str, str]:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
        if endpoint.api_key_env:
            key = os.environ.get(endpoint.api_key_env, "")
            headers = {k: v for k, v in headers.items() if k.lower() not in ("authorization", "x-api-key")}
            headers["Authorization"] = f"Bearer {key}"
            headers["x-api-key"] = key
        return headers

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        endpoint = self._endpoints.get(request.match_info["endpoint"])
        if endpoint is None:
            raise web.HTTPNotFound(text="unknown endpoint")
        rollout = request.match_info["rollout"]
        log_path = self._resolver.begin(rollout, request.match_info["endpoint"])
        if log_path is None:
            raise web.HTTPNotFound(text="unknown rollout")
        try:
            return await self._proxy(request, endpoint, log_path)
        finally:
            self._resolver.end(rollout)

    async def _proxy(self, request: web.Request, endpoint: EndpointConfig, log_path: Path) -> web.StreamResponse:
        tail = request.match_info["tail"]
        url = f"{endpoint.upstream.rstrip('/')}/{tail}"
        if request.query_string:
            url = f"{url}?{request.query_string}"
        body = await request.read()
        protocol = detect_protocol(tail)
        try:
            request_json = json.loads(body) if body else None
        except json.JSONDecodeError:
            request_json = None
        started = time.time()
        buffer = bytearray()
        status: int | None = None
        streamed = False
        error: str | None = None
        client_gone = False
        response: web.StreamResponse | None = None
        assert self._session is not None
        try:
            async with self._session.request(
                request.method, url, data=body, headers=self._upstream_headers(request, endpoint)
            ) as upstream:
                status = upstream.status
                content_type = upstream.headers.get("Content-Type", "application/json")
                streamed = "text/event-stream" in content_type
                if streamed:
                    response = web.StreamResponse(
                        status=status, headers={"Content-Type": content_type, "Cache-Control": "no-cache"}
                    )
                    await response.prepare(request)
                    async for data in upstream.content.iter_any():
                        buffer.extend(data)
                        try:
                            await response.write(data)
                        except (ConnectionError, RuntimeError):
                            client_gone = True  # closing the upstream aborts generation
                            break
                    if not client_gone:
                        try:
                            await response.write_eof()
                        except (ConnectionError, RuntimeError):
                            client_gone = True
                else:
                    buffer.extend(await upstream.read())
                    response = web.Response(body=bytes(buffer), status=status, headers={"Content-Type": content_type})
        except (ClientError, asyncio.TimeoutError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.warning("upstream %s failed: %s", url, error)
        finally:
            if request.method == "POST" and request_json is not None:
                text = buffer.decode("utf-8", errors="replace")
                record_response = response_record(protocol, streamed, text) if status is not None else {"message": None}
                await self._append(
                    log_path,
                    {
                        "ts": started,
                        "latency_s": round(time.time() - started, 3),
                        "method": request.method,
                        "path": tail,
                        "protocol": protocol,
                        "status": status if error is None else 502,
                        "stream": streamed,
                        "error": error,
                        "client_disconnected": client_gone,
                        "request": request_json,
                        "response": record_response,
                    },
                )
        if error is not None:
            if response is not None and response.prepared:
                return response  # headers already sent; the stream just ends
            return web.json_response({"error": {"message": f"gateway: {error}"}}, status=502)
        assert response is not None
        return response
