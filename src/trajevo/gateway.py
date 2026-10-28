"""Logging reverse proxy between CLIs (or trajevo sim) and the model server.

Clients use ``{gateway}/r/{endpoint}/{key}/...``; the rest of the path is forwarded to the
endpoint's upstream. Every model call is appended to the key's log with the full request,
the reassembled response, and the key / endpoint / kind it was registered with. Upstream
errors and client disconnects are logged too, so infrastructure failures can be told apart
from agent failures.

Keys are registered through an admin API protected by a token that spawned agents never
see. The registry lives in memory, so a restart drops every key (spawn detects this at
close). The gateway also injects the real upstream credential (``api_key_env``), so
settings files only ever hold a placeholder; it refuses to start if that variable is unset.

Only POSTs to the model-protocol paths in ``gateway.allowed_paths`` are forwarded: a session
holding a key must not reach the proxy's admin or key-management routes with the injected
credential. Refused requests are logged as ``blocked``; HEAD probes are answered locally and
logged as ``probe``. A key registered with a model has
every request pinned to that model (the original name is logged as ``requested_model``).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from trajevo.anthropic import anthropic_response_record
from trajevo.config import DEFAULT_ALLOWED_PATHS, EndpointConfig

log = logging.getLogger(__name__)

KINDS = ("rollout", "teacher", "sim")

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
    if tail.endswith("/messages") or tail == "messages":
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
    if protocol == "anthropic":
        return anthropic_response_record(streamed, text)
    return {"message": None, "raw": text[:2000]}


# --- key registry ---------------------------------------------------------------------


@dataclass(frozen=True)
class Registration:
    path: Path
    endpoint: str
    kind: str
    model: str | None = None  # every request of the key is pinned to this model


class RegistryResolver:
    """Registered keys -> log file, bound endpoint and kind; tracks requests in flight."""

    def __init__(self) -> None:
        self._entries: dict[str, Registration] = {}
        self._inflight: dict[str, int] = {}

    def register(self, key: str, path: Path, endpoint: str, kind: str, model: str | None = None) -> None:
        if key in self._entries:
            raise ValueError(f"key {key!r} is already registered")
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        if not path.is_absolute():
            raise ValueError("log path must be absolute")
        self._entries[key] = Registration(path, endpoint, kind, model)

    def unregister(self, key: str) -> Registration | None:
        return self._entries.pop(key, None)

    def registered(self, key: str) -> bool:
        return key in self._entries

    def lookup(self, key: str) -> Registration | None:
        return self._entries.get(key)

    def entries(self) -> list[Registration]:
        return list(self._entries.values())

    def begin(self, key: str, endpoint: str) -> Registration | None:
        registration = self._entries.get(key)
        if registration is None or registration.endpoint != endpoint:
            return None  # unknown key, or a key used for another model than it is bound to
        self._inflight[key] = self._inflight.get(key, 0) + 1
        return registration

    def end(self, key: str) -> None:
        remaining = self._inflight.get(key, 0) - 1
        if remaining > 0:
            self._inflight[key] = remaining
        else:
            self._inflight.pop(key, None)

    def inflight(self, key: str) -> int:
        return self._inflight.get(key, 0)


def _append_line(path: Path, line: str) -> None:
    if not path.parent.is_dir():
        # created at registration; gone means the attempt was packed and deleted (a request
        # that outlived its drain): never recreate it on the generation side
        log.warning("dropping a late log record: %s no longer exists", path.parent)
        return
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _count_lines(path: Path) -> int:
    if not path.exists():
        return 0
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


# --- server ---------------------------------------------------------------------------


class Gateway:
    def __init__(
        self,
        endpoints: Mapping[str, EndpointConfig],
        resolver: RegistryResolver,
        read_timeout_s: float = 600,
        admin_token: str | None = None,
        allowed_paths: Iterable[str] = DEFAULT_ALLOWED_PATHS,
    ) -> None:
        missing = [n for n, e in endpoints.items() if e.api_key_env and not os.environ.get(e.api_key_env)]
        if missing:
            raise ValueError(f"credential env var not set for endpoints {missing} (api_key_env)")
        self._endpoints = dict(endpoints)
        self._resolver = resolver
        self._read_timeout_s = read_timeout_s
        self._admin_token = admin_token
        self._allowed_paths = frozenset(p.strip("/") for p in allowed_paths)
        self._locks: dict[Path, asyncio.Lock] = {}
        self._seq: dict[Path, int] = {}
        self._session: ClientSession | None = None
        self._runner: web.AppRunner | None = None

    def app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024 * 1024)
        app.router.add_get("/_admin/health", self._health)
        app.router.add_post("/_admin/register", self._admin_register)
        app.router.add_post("/_admin/unregister", self._admin_unregister)
        app.router.add_get("/_admin/inflight/{key}", self._admin_inflight)
        app.router.add_route("*", "/r/{endpoint}/{key}/{tail:.*}", self._handle)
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

    # --- admin API -------------------------------------------------------------------
    def _authorized(self, request: web.Request) -> bool:
        if not self._admin_token:
            return False
        supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(supplied.encode(), self._admin_token.encode())

    def _registry(self, request: web.Request) -> RegistryResolver:
        if not self._authorized(request):
            raise web.HTTPForbidden(text="admin token required")
        return self._resolver

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "endpoints": sorted(self._endpoints)})

    async def _admin_register(self, request: web.Request) -> web.Response:
        registry = self._registry(request)
        body = await request.json()
        endpoint = body.get("endpoint")
        if endpoint not in self._endpoints:
            raise web.HTTPBadRequest(text=f"unknown endpoint {endpoint!r}")
        model = body.get("model")
        try:
            log_path = Path(str(body["log_path"]))
            registry.register(str(body["key"]), log_path, endpoint, str(body.get("kind", "rollout")),
                              str(model) if model else None)
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except KeyError as exc:
            raise web.HTTPBadRequest(text=f"missing field {exc}") from exc
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from exc
        return web.json_response({"ok": True})

    async def _admin_unregister(self, request: web.Request) -> web.Response:
        registry = self._registry(request)
        body = await request.json()
        registry.unregister(str(body.get("key", "")))
        # per-path locks and counters are kept: a request that outlived its drain may still append
        return web.json_response({"ok": True})

    async def _admin_inflight(self, request: web.Request) -> web.Response:
        registry = self._registry(request)
        key = request.match_info["key"]
        return web.json_response({"inflight": registry.inflight(key), "registered": registry.registered(key)})

    # --- proxy -------------------------------------------------------------------------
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
        endpoint_name = request.match_info["endpoint"]
        endpoint = self._endpoints.get(endpoint_name)
        if endpoint is None:
            raise web.HTTPNotFound(text="unknown endpoint")
        key = request.match_info["key"]
        registration = self._resolver.begin(key, endpoint_name)
        if registration is None:
            raise web.HTTPNotFound(text="unknown key")
        try:
            tail = request.match_info["tail"].strip("/")
            if request.method == "HEAD":
                return await self._probe(endpoint_name, key, registration, tail)
            if request.method != "POST" or tail not in self._allowed_paths:
                return await self._blocked(request, endpoint_name, key, registration, tail)
            return await self._proxy(request, endpoint, endpoint_name, key, registration)
        finally:
            self._resolver.end(key)

    async def _probe(self, endpoint_name: str, key: str, reg: Registration, tail: str) -> web.Response:
        """Connectivity probes (claude-code sends ``HEAD api/hello`` at start-up) are answered
        here: never forwarded, so they never carry the credential upstream."""
        await self._append(reg.path, {
            "ts": time.time(), "key": key, "endpoint": endpoint_name, "kind": reg.kind, "method": "HEAD",
            "path": tail, "protocol": "probe", "status": 200, "error": None,
        })
        return web.Response(status=200)

    async def _blocked(self, request: web.Request, endpoint_name: str, key: str, reg: Registration,
                       tail: str) -> web.Response:
        await self._append(reg.path, {
            "ts": time.time(), "key": key, "endpoint": endpoint_name, "kind": reg.kind, "method": request.method,
            "path": tail, "protocol": "blocked", "status": 403, "error": "path not allowed by the gateway",
        })
        return web.json_response({"error": {"message": f"gateway: {request.method} /{tail} is not allowed"}},
                                 status=403)

    async def _proxy(
        self, request: web.Request, endpoint: EndpointConfig, endpoint_name: str, key: str, reg: Registration
    ) -> web.StreamResponse:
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
        requested_model = None
        if reg.model and isinstance(request_json, dict) and request_json.get("model") not in (None, reg.model):
            requested_model = request_json["model"]
            request_json = {**request_json, "model": reg.model}
            body = json.dumps(request_json, ensure_ascii=False).encode("utf-8")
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
                    reg.path,
                    {
                        "ts": started,
                        "latency_s": round(time.time() - started, 3),
                        "key": key,
                        "endpoint": endpoint_name,
                        "kind": reg.kind,
                        "method": request.method,
                        "path": tail,
                        "protocol": protocol,
                        "status": status if error is None else 502,
                        "stream": streamed,
                        "error": error,
                        "client_disconnected": client_gone,
                        "request": request_json,
                        "response": record_response,
                        **({"requested_model": requested_model} if requested_model else {}),
                    },
                )
        if error is not None:
            if response is not None and response.prepared:
                return response  # headers already sent; the stream just ends
            return web.json_response({"error": {"message": f"gateway: {error}"}}, status=502)
        assert response is not None
        return response


# --- admin client (used by spawn and sim) ---------------------------------------------


class AdminError(RuntimeError):
    pass


class GatewayAdmin:
    """Registers keys with a running gateway. The token comes from the operator's env."""

    def __init__(self, admin_url: str, token: str) -> None:
        if not token:
            raise AdminError("gateway admin token is empty: set the env var named by gateway.admin_token_env")
        self._url = admin_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}

    async def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            async with ClientSession(timeout=ClientTimeout(total=30)) as session:
                async with session.request(method, f"{self._url}{path}", json=body, headers=self._headers) as resp:
                    text = await resp.text()
                    if resp.status != 200:
                        raise AdminError(f"gateway {path} -> {resp.status}: {text}")
                    return json.loads(text)
        except (ClientError, asyncio.TimeoutError) as exc:
            raise AdminError(f"gateway unreachable at {self._url}: {type(exc).__name__}: {exc}") from exc

    async def register(self, key: str, log_path: Path, endpoint: str, kind: str, model: str | None = None) -> None:
        await self._call("POST", "/_admin/register", {"key": key, "log_path": str(log_path.resolve()),
                                                      "endpoint": endpoint, "kind": kind, "model": model})

    async def unregister(self, key: str) -> None:
        await self._call("POST", "/_admin/unregister", {"key": key})

    async def status(self, key: str) -> dict[str, Any]:
        return await self._call("GET", f"/_admin/inflight/{key}")

    async def drain(self, key: str, timeout_s: float = 30) -> bool:
        """Wait until no request of ``key`` is in flight (its log is then complete)."""
        deadline = time.monotonic() + timeout_s
        while (await self.status(key))["inflight"]:
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True
