"""Model calls for the harness, in Anthropic Messages or OpenAI Chat form. Standard library only.

History stays in the protocol's own shape, and an assistant message goes back exactly as it came,
thinking and reasoning included: providers refuse a conversation whose reasoning was dropped."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import time
import urllib.error
import urllib.request

RETRIES = 4
TIMEOUT_S = 600
RETRYABLE = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
# A relay's refusal that depends on the route it picked, not on the request; the next try gets through.
ROUTE_REFUSAL = "must be passed back"


class ModelError(RuntimeError):
    """The model service failed for good; nothing about the task follows from this."""


@dataclass
class Reply:
    text: str
    calls: list[dict]  # {"id", "name", "arguments"}
    message: dict  # the assistant message as it goes back into the history
    tokens: int  # the context this call used, prompt and answer
    finish: str | None = None
    invalid: list[str] = field(default_factory=list)  # ids of calls with unparsable arguments


class Model:
    def __init__(self, settings: dict):
        self.protocol, self.url, self.model = settings["protocol"], settings["base_url"].rstrip("/"), settings["model"]
        self.key = settings.get("key") or os.environ.get(settings.get("key_env", ""), "")
        self.max_output = settings.get("max_output_tokens", 8192)
        self.extra = settings.get("extra") or {}

    def _post(self, path: str, body: dict, headers: dict) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        for attempt in range(RETRIES + 1):
            request = urllib.request.Request(self.url + path, data=data, headers={"Content-Type": "application/json", **headers})
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:500]
                if (exc.code not in RETRYABLE and ROUTE_REFUSAL not in detail) or attempt == RETRIES:
                    raise ModelError(f"HTTP {exc.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
                if attempt == RETRIES:
                    raise ModelError(f"{type(exc).__name__}: {exc}") from None
            time.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def user(self, text: str) -> dict:
        return {"role": "user", "content": text}

    def results(self, results: list[tuple[str, str, bool]]) -> list[dict]:
        """History messages for tool results, as (call id, text, is error)."""
        if self.protocol == "anthropic":
            return [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": ident, "content": text, "is_error": failed}
                                                 for ident, text, failed in results]}]
        return [{"role": "tool", "tool_call_id": ident, "content": text} for ident, text, _ in results]

    def complete(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        if self.protocol == "anthropic":
            return self._anthropic(system, messages, tools)
        return self._openai(system, messages, tools)

    def _anthropic(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        body = {"model": self.model, "max_tokens": self.max_output, "messages": messages, **self.extra}
        if system:
            body["system"] = system
        if tools:
            body["tools"] = [{"name": t["name"], "description": t.get("description", ""),
                              "input_schema": t.get("inputSchema") or {"type": "object", "properties": {}}} for t in tools]
        data = self._post("/v1/messages", body, {"x-api-key": self.key, "anthropic-version": "2023-06-01"})
        blocks = data.get("content")
        if not isinstance(blocks, list):
            raise ModelError(f"no content in the response: {str(data)[:300]}")
        usage = data.get("usage") or {}
        inp = usage.get("input_tokens") or 0
        cr = usage.get("cache_read_input_tokens") or 0
        cc = usage.get("cache_creation_input_tokens") or 0
        if (cr > 0 and inp >= cr + cc and "billing_usage" not in usage and "service_tier" not in usage
                and ("claude_cache_creation_5_m_tokens" in usage or "claude_cache_creation_1_h_tokens" in usage)):
            inp = inp - cr - cc
        tokens = inp + cr + cc + (usage.get("output_tokens") or 0)
        return Reply(text="".join(b.get("text", "") for b in blocks if b.get("type") == "text"),
                     calls=[{"id": b["id"], "name": b["name"], "arguments": b.get("input") or {}}
                            for b in blocks if b.get("type") == "tool_use"],
                     message={"role": "assistant", "content": blocks}, tokens=tokens, finish=data.get("stop_reason"))

    def _openai(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        body = {"model": self.model, "max_tokens": self.max_output, **self.extra,
                "messages": ([{"role": "system", "content": system}] if system else []) + messages}
        if tools:
            body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                              "parameters": t.get("inputSchema") or {"type": "object", "properties": {}}}} for t in tools]
        data = self._post("/chat/completions", body, {"Authorization": f"Bearer {self.key}"})
        choices = data.get("choices")
        if not choices:
            raise ModelError(f"no choices in the response: {str(data)[:300]}")
        message, calls, invalid = choices[0].get("message") or {}, [], []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except ValueError:
                arguments = {}
                invalid.append(call.get("id"))
            calls.append({"id": call.get("id"), "name": function.get("name", ""), "arguments": arguments})
        usage = data.get("usage") or {}
        return Reply(text=message.get("content") or "", calls=calls, message={**message, "role": "assistant"},
                     tokens=usage.get("total_tokens") or 0, finish=choices[0].get("finish_reason"), invalid=invalid)
