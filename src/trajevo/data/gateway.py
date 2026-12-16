"""Recording reverse proxy between the executing harness (and the simulated user) and the model
server. It belongs to the execution side; its logs are what TrajEvo reconstructs trajectories
from, so any execution side must produce logs in this format (needs the ``trajevo`` package).

Clients use ``{gateway}/r/{run_id}/{kind}/{endpoint}/{tail}``: ``kind`` is ``agent`` (the
harness under test) or ``sim`` (the simulated user), ``endpoint`` names an upstream from the
gateway config and ``tail`` is forwarded to it. Every call is appended to
``<log_dir>/<log_group>/<run_id>.jsonl`` (the endpoint's ``log_group``, none by default) with the
full request, the reassembled response, status and latency; upstream errors and client disconnects are logged too, so serving failures can be
told apart from agent failures. ``GET /_inflight/{run_id}`` reports requests still running
(wait for 0 before reading a log).

The gateway injects the endpoint's configured ``api_key``, so harness settings only
hold a placeholder. Client credentials never select the upstream key. Only POSTs to
``allowed_paths`` are forwarded (refused requests are logged as ``blocked``); HEAD probes are
answered locally (``probe``). An endpoint with ``model`` pins every request to that model
(the requested name is logged as ``requested_model``). Bind it to localhost or a private
network: anyone who reaches it can spend the injected credential.

Some relays route each call to one of several upstreams, and some of those refuse requests the
others serve. Such a refusal (``REROUTED_REFUSALS``) is sent again, at most
``REFUSAL_RETRIES`` times, before the client sees anything; each refused attempt is logged with
``retried: true``. A refused request produced nothing, so nothing is bought twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import hmac
import hashlib
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from aiohttp import ClientConnectionResetError, ClientError, ClientSession, ClientTimeout, web
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from trajevo.data.compact import Recent
from trajevo.data.records import anthropic_response_record, non_thinking_chars, normalize_anthropic_usage

log = logging.getLogger(__name__)

# Model-protocol paths the gateway forwards; everything else is refused and logged as blocked.
DEFAULT_ALLOWED_PATHS = ("v1/messages", "v1/messages/count_tokens", "v1/chat/completions", "v1/responses", "responses")
# HTTP 400 bodies that depend on which upstream a relay picked, not on the request. Seen: a relay
# route that drops the thinking a client passes back, while DeepSeek's thinking mode requires it.
REROUTED_REFUSALS = (re.compile(r"(reasoning_content|content\[\]\.thinking).{0,40}must be passed back"),)
REFUSAL_RETRIES = 3
# A pooled connection the upstream already closed fails while the request is written, before
# anything reaches the upstream: it is sent again on a new connection, nothing is bought twice.
STALE_RETRIES = 2
# A streaming model call usually shows its first bytes at once; a relay silent this long has hung.
# Busy relays queue whole requests before answering, seen taking up to eight minutes and then
# answering well, so the cut-off is generous: cutting earlier only queues the call again.
FIRST_BYTE_TIMEOUT_S = 600


class _Cfg(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class EndpointConfig(_Cfg):
    upstream: str  # e.g. http://127.0.0.1:4000 (no trailing /v1)
    model: str | None = None  # every request through this endpoint is pinned to this model
    api_key: SecretStr | None = Field(default=None, min_length=1)  # null for unauthenticated endpoints
    auth_header: Literal["both", "x-api-key", "bearer"] = "both"  # how the secret is sent upstream
    access_token: SecretStr | None = None  # per-role gateway capability, never the upstream key
    log_group: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{0,31}$")  # the folder of log_dir its logs go to


class GatewayConfig(_Cfg):
    host: str = "127.0.0.1"
    port: int = 8100
    log_dir: Path
    # Optional per-log_group target directories (used by host-process gateway on Windows/Linux so
    # `sessions` and `trials` write straight to their real directories without OS symlinks).
    log_group_dirs: dict[str, Path] = Field(default_factory=dict)
    endpoints: dict[str, EndpointConfig] = Field(min_length=1)
    allowed_paths: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_PATHS), min_length=1)
    read_timeout_s: float = Field(default=600, gt=0)


def load_gateway_config(path: str | Path) -> GatewayConfig:
    path = Path(path).resolve()
    data = dict(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    if "log_dir" in data:
        log_dir = Path(str(data["log_dir"])).expanduser()
        data["log_dir"] = log_dir if log_dir.is_absolute() else (path.parent / log_dir).resolve()
    if isinstance(data.get("log_group_dirs"), dict):
        resolved_groups: dict[str, Path] = {}
        for group_name, raw_target in data["log_group_dirs"].items():
            target = Path(str(raw_target)).expanduser()
            resolved_groups[str(group_name)] = target if target.is_absolute() else (path.parent / target).resolve()
        data["log_group_dirs"] = resolved_groups
    return GatewayConfig.model_validate(data)


KINDS = ("agent", "sim")
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
LOG_SUFFIX = ".jsonl"

_DROP_REQUEST_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "keep-alive",
                         "accept-encoding"}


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
        payload = line[len("data:"):].strip()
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
    if protocol == "openai_responses":
        if streamed:
            events = _iter_sse_data(text)
            terminal = next((e for e in reversed(events) if e.get("type") in
                             ("response.completed", "response.incomplete", "response.failed")), {})
            body = terminal.get("response") or {}
            if not body:
                return {"message": None, "error": "response stream has no terminal event"}
        else:
            try:
                body = json.loads(text)
            except ValueError:
                return {"message": None, "error": "invalid Responses JSON"}
        from trajevo.data.records import normalize_responses_output
        return {"message": normalize_responses_output(body.get("output") or []),
                "output": body.get("output") or [],
                "finish_reason": "stop" if body.get("status") == "completed" else "length",
                "usage": body.get("usage"), "response_id": body.get("id"),
                **({"error": body["error"]} if body.get("error") else {})}
    if protocol == "openai_chat":
        if streamed:
            return assemble_openai_stream(text)
        try:
            body = json.loads(text)
            choice = body["choices"][0]
            return {"message": choice["message"], "finish_reason": choice.get("finish_reason"),
                    "usage": body.get("usage")}
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            return {"message": None, "raw": text[:2000]}
    if protocol == "anthropic":
        return anthropic_response_record(streamed, text)
    return {"message": None, "raw": text[:2000]}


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
        self,
        endpoints: Mapping[str, EndpointConfig],
        log_dir: Path,
        read_timeout_s: float = 600,
        allowed_paths: Iterable[str] = DEFAULT_ALLOWED_PATHS,
        log_group_dirs: Mapping[str, Path] | None = None,
    ) -> None:
        self._endpoints = dict(endpoints)
        self._log_dir = log_dir
        self._log_group_dirs = dict(log_group_dirs or {})
        self._read_timeout_s = read_timeout_s
        self._allowed_paths = frozenset(p.strip("/") for p in allowed_paths)
        self._locks: dict[str, asyncio.Lock] = {}
        self._seq: dict[str, int] = {}
        self._inflight: dict[str, int] = {}
        self._recent = Recent()
        # Per-(endpoint, model, usage keyset) proof that a relay follows standard exclusive
        # Anthropic usage (observed 0 < input_tokens < cache_read_input_tokens): disables
        # normalization automatically without cross-contaminating other models on the same endpoint.
        self._exclusive_usage: set[tuple[str, str, tuple[str, ...]]] = set()
        self._session: ClientSession | None = None
        self._runner: web.AppRunner | None = None

    def log_path(self, run_id: str, endpoint: str | None = None) -> Path:
        group = self._endpoints[endpoint].log_group if endpoint in self._endpoints else None
        if group and group in self._log_group_dirs:
            return self._log_group_dirs[group] / f"{run_id}{LOG_SUFFIX}"
        return (self._log_dir / group if group else self._log_dir) / f"{run_id}{LOG_SUFFIX}"

    def app(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024 * 1024)
        app.router.add_get("/_health", self._health)
        app.router.add_get("/_inflight/{run_id}", self._inflight_handler)
        app.router.add_route("*", "/r/{run_id}/{kind}/{endpoint}/{tail:.*}", self._handle)
        app.on_startup.append(self._open_session)
        app.on_cleanup.append(self._close_session)
        return app

    async def _open_session(self, _app: web.Application) -> None:
        timeout = ClientTimeout(total=None, sock_connect=30, sock_read=self._read_timeout_s)
        # trust_env so HTTPS_PROXY/NO_PROXY route upstream model calls through the host proxy
        # (the image bakes these in for Huawei's egress); otherwise aiohttp ignores them.
        self._session = ClientSession(timeout=timeout, trust_env=True)

    async def _close_session(self, _app: web.Application) -> None:
        if self._session is not None:
            await self._session.close()

    async def start(self, host: str, port: int) -> None:
        self._runner = web.AppRunner(self.app())
        await self._runner.setup()
        await web.TCPSite(self._runner, host, port).start()
        log.info("gateway listening on %s:%d, logs in %s", host, port, self._log_dir)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @property
    def port(self) -> int | None:
        """The bound port (useful after ``start(host, 0)``)."""
        if self._runner is None or not self._runner.addresses:
            return None
        return int(self._runner.addresses[0][1])

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "endpoints": sorted(self._endpoints)})

    async def _inflight_handler(self, request: web.Request) -> web.Response:
        return web.json_response({"inflight": self._inflight.get(request.match_info["run_id"], 0)})

    async def _append(self, run_id: str, record: dict[str, Any]) -> None:
        path = self.log_path(run_id, record.get("endpoint"))
        log_key = str(path)  # one log per record and folder
        lock = self._locks.setdefault(log_key, asyncio.Lock())
        async with lock:
            if log_key in self._seq and not path.exists():
                # The host moved the log away (a trial bought again keeps the failed run beside it):
                # the new log starts at 0, and nothing in it may be stored against the old one.
                self._seq.pop(log_key)
                self._recent.forget(log_key)
            if log_key not in self._seq:
                self._seq[log_key] = await asyncio.to_thread(_count_lines, path)
            seq = self._seq[log_key]
            if "request" in record:  # kept as its difference from a recent request of the same log
                stored, delta = self._recent.compact(log_key, seq, record["request"])
                record = {**record, "request": stored, **({"delta": delta} if delta else {})}
            line = json.dumps({"seq": seq, **record}, ensure_ascii=False) + "\n"
            self._seq[log_key] += 1
            await asyncio.to_thread(_append_line, path, line)

    def _upstream_headers(self, request: web.Request, endpoint: EndpointConfig) -> dict[str, str]:
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() not in _DROP_REQUEST_HEADERS | {"authorization", "x-api-key"}}
        if endpoint.api_key is not None:
            key = endpoint.api_key.get_secret_value()
            if endpoint.auth_header in ("both", "bearer"):
                headers["Authorization"] = f"Bearer {key}"
            if endpoint.auth_header in ("both", "x-api-key"):
                headers["x-api-key"] = key
        return headers

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        run_id, kind = request.match_info["run_id"], request.match_info["kind"]
        endpoint_name = request.match_info["endpoint"]
        endpoint = self._endpoints.get(endpoint_name)
        if not RUN_ID.match(run_id) or kind not in KINDS or endpoint is None:
            raise web.HTTPNotFound(text="expected /r/<run_id>/<agent|sim>/<endpoint>/...")
        if endpoint.access_token is not None:
            given = request.headers.get("x-api-key") or request.headers.get("Authorization", "").removeprefix("Bearer ")
            expected = hmac.new(endpoint.access_token.get_secret_value().encode(), run_id.encode(), hashlib.sha256).hexdigest()
            if not secrets.compare_digest(given, expected):
                raise web.HTTPForbidden(text="invalid gateway capability")
        base = {"run_id": run_id, "kind": kind, "endpoint": endpoint_name, "method": request.method}
        self._inflight[run_id] = self._inflight.get(run_id, 0) + 1
        try:
            tail = request.match_info["tail"].strip("/")
            if request.method == "HEAD":
                # claude-code probes ``HEAD api/hello`` at start-up: never forwarded
                await self._append(run_id, {**base, "ts": time.time(), "path": tail, "protocol": "probe",
                                            "status": 200, "error": None})
                return web.Response(status=200)
            if request.method != "POST" or tail not in self._allowed_paths:
                await self._append(run_id, {**base, "ts": time.time(), "path": tail, "protocol": "blocked",
                                            "status": 403, "error": "path not allowed by the gateway"})
                return web.json_response({"error": {"message": f"gateway: {request.method} /{tail} is not allowed"}},
                                         status=403)
            return await self._proxy(request, endpoint, run_id, base)
        finally:
            remaining = self._inflight.get(run_id, 0) - 1
            if remaining > 0:
                self._inflight[run_id] = remaining
            else:
                self._inflight.pop(run_id, None)

    async def _send(self, request: web.Request, url: str, body: bytes, endpoint: EndpointConfig,
                    refused, first_byte_s: float | None) -> tuple[Any, bytes | None, float | None]:
        """The upstream response, after sending again on a refusal another route would serve.
        Returns the response, for a 400 its already read body, and when its first byte is due."""
        assert self._session is not None
        for attempt in range(REFUSAL_RETRIES + 1):
            attempted = time.time()
            due = time.monotonic() + first_byte_s if first_byte_s else None
            for stale in range(STALE_RETRIES + 1):
                try:
                    upstream = await asyncio.wait_for(self._session.request(
                        request.method, url, data=body, headers=self._upstream_headers(request, endpoint)), first_byte_s)
                    break
                except ClientConnectionResetError:
                    if stale == STALE_RETRIES:
                        raise
                    log.info("a pooled upstream connection was closed; sending again (%d/%d)", stale + 1, STALE_RETRIES)
            if upstream.status != 400:
                return upstream, None, due
            text = await upstream.read()
            upstream.release()
            decoded = text.decode("utf-8", errors="replace")
            if attempt == REFUSAL_RETRIES or not any(pattern.search(decoded) for pattern in REROUTED_REFUSALS):
                return upstream, text, due
            log.info("upstream refused a request another route serves; sending it again (%d/%d)", attempt + 1, REFUSAL_RETRIES)
            await refused(attempted, decoded)
            await asyncio.sleep(0.5 * (attempt + 1))
        raise AssertionError("unreachable")

    def _normalize_usage(self, endpoint_name: str, model_name: str, usage: Any, request_chars: int | None,
                         schema_hint: dict[str, Any] | None = None) -> tuple[Any, bool]:
        if not isinstance(usage, dict):
            return usage, False
        combined = {**(schema_hint or {}), **usage}
        schema_key = (endpoint_name, model_name, tuple(sorted(combined.keys())))
        inp = usage.get("input_tokens")
        cr = usage.get("cache_read_input_tokens") or 0
        cc = usage.get("cache_creation_input_tokens") or 0
        if (isinstance(inp, int) and not isinstance(inp, bool)
                and isinstance(cr, int) and not isinstance(cr, bool)
                and isinstance(cc, int) and not isinstance(cc, bool)
                and cr > 0 and 0 < inp < cr + cc):
            self._exclusive_usage.add(schema_key)
            return usage, False
        return normalize_anthropic_usage(
            usage,
            request_chars=request_chars,
            proven_exclusive=schema_key in self._exclusive_usage,
            schema_hint=schema_hint,
        )

    def _rewrite_anthropic_sse_line(self, line: bytes, endpoint_name: str, model_name: str,
                                    request_chars: int | None, state: dict[str, Any]) -> bytes:
        """Inspect only SSE `data:` lines carrying `"usage"` so normal deltas pass zero-copy."""
        if b'"usage"' not in line or not line.startswith(b"data:"):
            return line
        newline = b"\r\n" if line.endswith(b"\r\n") else (b"\n" if line.endswith(b"\n") else b"")
        payload = line[len(b"data:"):len(line) - len(newline)].strip()
        if not payload or payload == b"[DONE]":
            return line
        try:
            event = json.loads(payload)
        except ValueError:
            return line
        if not isinstance(event, dict):
            return line
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                state["start_usage"] = dict(usage)
                fixed, changed = self._normalize_usage(endpoint_name, model_name, usage, request_chars)
                if changed:
                    state["raw_usage"] = {**(state.get("raw_usage") or {}), **usage}
                    state["normalized"] = True
                    event = {**event, "message": {**message, "usage": fixed}}
                    return b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8") + newline
        elif kind == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                hint = state.get("start_usage")
                fixed, changed = self._normalize_usage(endpoint_name, model_name, usage, request_chars, schema_hint=hint)
                if changed:
                    state["raw_usage"] = {**(state.get("raw_usage") or {}), **usage}
                    state["normalized"] = True
                    event = {**event, "usage": fixed}
                    return b"data: " + json.dumps(event, ensure_ascii=False).encode("utf-8") + newline
        return line

    def _rewrite_anthropic_json(self, raw: bytes, endpoint_name: str, model_name: str,
                                request_chars: int | None, state: dict[str, Any]) -> bytes:
        if b'"usage"' not in raw:
            return raw
        try:
            body = json.loads(raw)
        except ValueError:
            return raw
        if not isinstance(body, dict) or not isinstance(body.get("usage"), dict):
            return raw
        usage = body["usage"]
        fixed, changed = self._normalize_usage(endpoint_name, model_name, usage, request_chars)
        if not changed:
            return raw
        state["raw_usage"] = dict(usage)
        state["normalized"] = True
        return json.dumps({**body, "usage": fixed}, ensure_ascii=False).encode("utf-8")

    async def _proxy(self, request: web.Request, endpoint: EndpointConfig, run_id: str,
                     base: dict[str, Any]) -> web.StreamResponse:
        tail = request.match_info["tail"]
        endpoint_name = base["endpoint"]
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
        if endpoint.model and isinstance(request_json, dict) and request_json.get("model") not in (None, endpoint.model):
            requested_model = request_json["model"]
            request_json = {**request_json, "model": endpoint.model}
            body = json.dumps(request_json, ensure_ascii=False).encode("utf-8")
        request_chars = non_thinking_chars(request_json) if protocol == "anthropic" else None
        model_name = str((request_json.get("model") if isinstance(request_json, dict) else None) or endpoint.model or "")
        usage_state: dict[str, Any] = {}
        started = time.time()
        buffer = bytearray()
        status: int | None = None
        streamed = False
        error: str | None = None
        client_gone = False
        response: web.StreamResponse | None = None
        recorded = False

        async def record() -> None:
            nonlocal recorded
            if recorded or request_json is None:
                return
            recorded = True
            text = buffer.decode("utf-8", errors="replace")
            resp_record = (
                {**response_record(protocol, streamed, text),
                 **({"raw": text[:2000]} if status >= 400 else {}),
                 **({"raw_usage": usage_state["raw_usage"]} if usage_state.get("raw_usage") else {})}
                if status is not None else {"message": None}
            )
            await self._append(run_id, {
                **base, "ts": started, "latency_s": round(time.time() - started, 3), "path": tail,
                "protocol": protocol, "status": status if error is None else 502, "stream": streamed,
                "error": error, "client_disconnected": client_gone, "request": request_json,
                # An error body is kept as text: providers send some under an event-stream type.
                "response": resp_record,
                **({"usage_normalized": True} if usage_state.get("normalized") else {}),
                **({"requested_model": requested_model} if requested_model else {}),
            })
        async def refused(attempted: float, text: str) -> None:
            if request_json is not None:
                await self._append(run_id, {
                    **base, "ts": attempted, "latency_s": round(time.time() - attempted, 3), "path": tail,
                    "protocol": protocol, "status": 400, "stream": False, "error": None, "client_disconnected": False,
                    "request": request_json, "response": {"message": None, "raw": text[:2000]}, "retried": True,
                    **({"requested_model": requested_model} if requested_model else {}),
                })
        assert self._session is not None
        try:
            # Only a streaming call: a non-streaming one sends nothing until the whole answer is ready.
            first_byte_s = FIRST_BYTE_TIMEOUT_S if isinstance(request_json, dict) and request_json.get("stream") else None
            upstream, prefetched, due = await self._send(request, url, body, endpoint, refused, first_byte_s)
            async with upstream:
                status = upstream.status
                content_type = upstream.headers.get("Content-Type", "application/json")
                streamed = "text/event-stream" in content_type
                if prefetched is not None:  # an error body, already read to decide on sending again
                    buffer.extend(prefetched)
                    response = web.Response(body=bytes(buffer), status=status, headers={"Content-Type": content_type})
                elif streamed:
                    # Headers go out with the first bytes, so a silent upstream still gets a clean 502.
                    first = await asyncio.wait_for(upstream.content.readany(), max(0, due - time.monotonic()) if due else None)
                    response = web.StreamResponse(status=status, headers={"Content-Type": content_type,
                                                                          "Cache-Control": "no-cache"})
                    await response.prepare(request)
                    rewrite_sse = protocol == "anthropic" and status == 200
                    pending = bytearray()
                    while data := first or await upstream.content.readany():
                        first = b""
                        if rewrite_sse:
                            pending.extend(data)
                            while (nl := pending.find(b"\n")) != -1:
                                raw_line = bytes(pending[:nl + 1])
                                del pending[:nl + 1]
                                out_line = self._rewrite_anthropic_sse_line(raw_line, endpoint_name, model_name, request_chars, usage_state)
                                buffer.extend(out_line)
                                try:
                                    await response.write(out_line)
                                except (ConnectionError, RuntimeError):
                                    client_gone = True
                                    break
                            if client_gone:
                                break
                        else:
                            buffer.extend(data)
                            try:
                                await response.write(data)
                            except (ConnectionError, RuntimeError):
                                client_gone = True  # closing the upstream aborts generation
                                break
                    if rewrite_sse and pending and not client_gone:
                        out_line = self._rewrite_anthropic_sse_line(bytes(pending), endpoint_name, model_name, request_chars, usage_state)
                        buffer.extend(out_line)
                        try:
                            await response.write(out_line)
                        except (ConnectionError, RuntimeError):
                            client_gone = True
                    if not client_gone:
                        # Recorded before the client sees the end: an agent that stops on this
                        # response is judged by it, never by the call before.
                        await record()
                        try:
                            await response.write_eof()
                        except (ConnectionError, RuntimeError):
                            client_gone = True
                else:
                    raw_body = await upstream.read()
                    if protocol == "anthropic" and status == 200:
                        raw_body = self._rewrite_anthropic_json(raw_body, endpoint_name, model_name, request_chars, usage_state)
                    buffer.extend(raw_body)
                    response = web.Response(body=bytes(buffer), status=status, headers={"Content-Type": content_type})
        except (ClientError, asyncio.TimeoutError) as exc:
            error = f"{type(exc).__name__}: {str(exc) or 'no answer in time'}"
            log.warning("upstream %s failed: %s", url, error)
        finally:
            await record()
        if error is not None:
            if response is not None and response.prepared:
                return response  # headers already sent; the stream just ends
            return web.json_response({"error": {"message": f"gateway: {error}"}}, status=502)
        assert response is not None
        return response


async def wait_drained(base_url: str, run_id: str, timeout_s: float = 30) -> bool:
    """Wait until no request of ``run_id`` is in flight (its log is then complete)."""
    deadline = time.monotonic() + timeout_s
    async with ClientSession(timeout=ClientTimeout(total=10)) as session:
        while True:
            async with session.get(f"{base_url.rstrip('/')}/_inflight/{run_id}") as resp:
                if not (await resp.json())["inflight"]:
                    return True
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.05)


def main(argv: list[str] | None = None) -> int:
    """``python gateway.py --config gateway.yaml [--port N]``: serve until interrupted."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="TrajEvo recording gateway")
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)
    config = load_gateway_config(args.config)
    gateway = Gateway(
        config.endpoints,
        config.log_dir,
        config.read_timeout_s,
        config.allowed_paths,
        log_group_dirs=config.log_group_dirs,
    )
    port = args.port or config.port

    async def serve() -> None:
        await gateway.start(config.host, port)
        print(f"gateway on http://{config.host}:{port}/r/<run_id>/<agent|sim>/<endpoint>/...",
              file=sys.stderr, flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            await gateway.stop()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
