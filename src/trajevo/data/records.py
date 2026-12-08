"""Model protocol records: assemble streamed responses and normalize Anthropic, Chat and
Responses requests into one message format. Used by the gateway and by reconstruction."""
from __future__ import annotations
import json
from typing import Any

# --- Anthropic protocol -----------------------------------------------------------------------------

FINISH_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
}


def non_thinking_chars(request: Any) -> int:
    """Approximate character count of an Anthropic request excluding historical thinking blocks."""
    if not isinstance(request, dict):
        return 0
    total = 0
    if system := request.get("system"):
        total += len(system) if isinstance(system, str) else len(json.dumps(system, ensure_ascii=False))
    if tools := request.get("tools"):
        total += len(json.dumps(tools, ensure_ascii=False))
    for message in request.get("messages") or ():
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") in ("thinking", "redacted_thinking"):
                    continue
                total += len(json.dumps(block, ensure_ascii=False))
    return total


def normalize_anthropic_usage(
    usage: Any,
    *,
    request_chars: int | None = None,
    proven_exclusive: bool = False,
    schema_hint: dict[str, Any] | None = None,
) -> tuple[Any, bool]:
    """Fix relays that put total prompt_tokens into Anthropic `input_tokens` alongside
    `cache_read_input_tokens` (double-counting cached tokens and halving effective context).

    Returns ``(normalized_usage, changed)``. Safe for standard Anthropic upstreams:
    - requires `cache_read_input_tokens > 0` and `input_tokens >= cache_read + cache_creation`;
    - stops immediately once a schema has ever shown standard exclusive semantics (`proven_exclusive`);
    - fires only when physical char/token density proves double-counting OR the known inclusive
      relay schema signature is matched (with significant cache overlap).
    """
    if not isinstance(usage, dict):
        return usage, False
    inp = usage.get("input_tokens")
    cache_read = usage.get("cache_read_input_tokens") or 0
    cache_create = usage.get("cache_creation_input_tokens") or 0
    if (isinstance(inp, bool) or not isinstance(inp, int)
            or isinstance(cache_read, bool) or not isinstance(cache_read, int)
            or isinstance(cache_create, bool) or not isinstance(cache_create, int)):
        return usage, False
    if cache_read <= 0 or inp < cache_read + cache_create or proven_exclusive:
        return usage, False

    combined = {**(schema_hint or {}), **usage}
    known_inclusive_schema = (
        ("claude_cache_creation_5_m_tokens" in combined or "claude_cache_creation_1_h_tokens" in combined)
        and "billing_usage" not in combined
        and "service_tier" not in combined
    )
    total_if_exclusive = inp + cache_read + cache_create
    physics_double = (
        request_chars is not None
        and request_chars > 0
        and cache_read * 5 >= inp  # >=20% cache overlap so density separation is decisive
        and (request_chars / total_if_exclusive) < 2.9
        and (request_chars / max(inp, 1)) >= 3.2
    )
    if not (known_inclusive_schema or physics_double):
        return usage, False
    fixed = dict(usage)
    fixed["input_tokens"] = inp - cache_read - cache_create
    return fixed, True


def _sse_events(raw: str) -> list[dict[str, Any]]:
    events = []
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def assemble_anthropic_stream(raw: str) -> dict[str, Any]:
    """Merge message_start / content_block_* / message_delta events into one message.

    Returns ``{message, finish_reason, usage}`` (+ ``error``); ``message.content`` is the
    native block list. Repeated ``message_start`` events (seen with some proxies) are ignored.
    """
    blocks: dict[int, dict[str, Any]] = {}
    partial_json: dict[int, list[str]] = {}
    started = False
    stop_reason = None
    usage: dict[str, Any] = {}
    error = None
    for event in _sse_events(raw):
        kind = event.get("type")
        if kind == "message_start" and not started:
            started = True
            usage.update((event.get("message") or {}).get("usage") or {})
        elif kind == "content_block_start":
            index = int(event.get("index", len(blocks)))
            blocks[index] = dict(event.get("content_block") or {})
        elif kind == "content_block_delta":
            index = int(event.get("index", 0))
            block = blocks.setdefault(index, {"type": "text", "text": ""})
            delta = event.get("delta") or {}
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta.get("text", "")
            elif dtype == "input_json_delta":
                partial_json.setdefault(index, []).append(delta.get("partial_json", ""))
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
        elif kind == "message_delta":
            stop_reason = (event.get("delta") or {}).get("stop_reason") or stop_reason
            usage.update(event.get("usage") or {})
        elif kind == "error":
            error = event.get("error") or event
    for index, parts in partial_json.items():
        text = "".join(parts)
        try:
            blocks[index]["input"] = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError:
            blocks[index]["input"] = text  # kept as a string; flagged later as invalid arguments
    message = {"role": "assistant", "content": [blocks[i] for i in sorted(blocks)]}
    result: dict[str, Any] = {"message": message if started or blocks else None,
                              "finish_reason": stop_reason, "usage": usage or None}
    if error is not None:
        result["error"] = error
    return result


def anthropic_response_record(streamed: bool, text: str) -> dict[str, Any]:
    if streamed:
        return assemble_anthropic_stream(text)
    try:
        body = json.loads(text)
    except json.JSONDecodeError:
        return {"message": None, "raw": text[:2000]}
    if not isinstance(body, dict) or body.get("type") == "error" or "content" not in body:
        return {"message": None, "raw": text[:2000], "error": (body or {}).get("error") if isinstance(body, dict) else None}
    return {
        "message": {"role": "assistant", "content": body.get("content") or []},
        "finish_reason": body.get("stop_reason"),
        "usage": body.get("usage"),
    }


# --- normalisation to the internal (OpenAI-chat style) shape ------------------------


def _block_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text", "")))
                elif block.get("type") == "image":
                    parts.append("[image]")
            else:
                parts.append(str(block))
        return "\n".join(p for p in parts if p)
    return str(content)


def _arguments(value: Any) -> str:
    if isinstance(value, str):
        return value  # unparseable partial JSON from the stream
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def normalize_assistant(content: Any) -> dict[str, Any]:
    """Anthropic assistant content (string or blocks) -> internal assistant message."""
    if isinstance(content, str) or content is None:
        return {"role": "assistant", "content": content or None}
    texts, calls, thinking = [], [], []
    for block in content:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            texts.append(str(block.get("text", "")))
        elif kind == "tool_use":
            calls.append({
                "id": block.get("id"),
                "type": "function",
                "function": {"name": block.get("name", ""), "arguments": _arguments(block.get("input"))},
            })
        elif kind in ("thinking", "redacted_thinking"):
            thinking.append(str(block.get("thinking", "")))
    message: dict[str, Any] = {"role": "assistant", "content": "".join(texts) or None}
    if calls:
        message["tool_calls"] = calls
    if any(thinking):
        message["reasoning_content"] = "".join(thinking)
    return message


def _normalize_user(content: Any) -> list[dict[str, Any]]:
    """A user turn may carry tool results and text; tool results become ``tool`` messages.

    Tool messages are emitted before any text so they stay immediately after the assistant's
    ``tool_calls`` (the OpenAI chat schema order the claude-code-proxy's Anthropic→OpenAI
    conversion enforces), rather than preserving the request's block order.
    """
    if isinstance(content, str) or content is None:
        return [{"role": "user", "content": content or ""}]
    tools: list[dict[str, Any]] = []
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            parts.append(str(block))
        elif block.get("type") == "tool_result":
            tools.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                          "content": _block_text(block.get("content"))})
        elif block.get("type") == "text":
            parts.append(str(block.get("text", "")))
        elif block.get("type") == "image":
            parts.append("[image]")
    if parts:
        tools.append({"role": "user", "content": "\n".join(parts)})
    return tools or [{"role": "user", "content": ""}]


def normalize_request(request: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Anthropic request -> (internal messages, internal tool schemas)."""
    messages: list[dict[str, Any]] = []
    system = _block_text(request.get("system"))
    if system:
        messages.append({"role": "system", "content": system})
    for message in request.get("messages") or []:
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            messages.append(normalize_assistant(message.get("content")))
        elif message.get("role") == "system":
            # harness context sent inside the conversation (claude-code: agent types, reminders)
            messages.append({"role": "system", "content": _block_text(message.get("content"))})
        else:
            messages.extend(_normalize_user(message.get("content")))
    tools = [
        {
            "type": "function",
            "function": {
                "name": tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema") or {},
            },
        }
        for tool in request.get("tools") or []
        if isinstance(tool, dict)
    ]
    return messages, tools


def normalize_finish(stop_reason: str | None) -> str | None:
    if stop_reason is None:
        return None
    return FINISH_MAP.get(stop_reason, stop_reason)


def normalize_responses_output(items: list[dict]) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": ""}
    for item in items:
        if item.get("type") == "function_call":
            message.setdefault("tool_calls", []).append({
                "id": item.get("call_id"), "type": "function",
                "function": {"name": item.get("name"), "arguments": item.get("arguments", "{}")},
            })
        elif item.get("type") == "message":
            message["content"] += "".join(c.get("text", "") for c in item.get("content", [])
                                            if c.get("type") in ("output_text", "text"))
        elif item.get("type") == "reasoning":
            message["reasoning_content"] = "\n".join(c.get("text", "") for c in item.get("summary", []))
    return message


def normalize_responses_request(request: dict) -> tuple[list[dict], list[dict]]:
    messages = []
    if request.get("instructions"):
        messages.append({"role": "system", "content": request["instructions"]})
    items = request.get("input") or []
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    for item in items:
        kind = item.get("type", "message")
        if kind == "function_call_output":
            messages.append({"role": "tool", "tool_call_id": item.get("call_id"), "content": item.get("output", "")})
        elif kind in ("function_call", "reasoning"):
            messages.append(normalize_responses_output([item]))
        elif kind == "message":
            content = item.get("content", "")
            if isinstance(content, list):
                content = [{"type": "text", "text": c.get("text", "")} if c.get("type") in
                           ("input_text", "output_text", "text") else c for c in content]
            messages.append({"role": item.get("role", "user"), "content": content})
    tools = []
    def add_tools(items, namespace=""):
        for tool in items:
            if tool.get("type") == "namespace":
                add_tools(tool.get("tools", []), namespace + tool["name"] + ".")
            elif tool.get("type") == "function":
                function = {k: tool[k] for k in ("name", "description", "parameters", "strict") if k in tool}
                function["name"] = namespace + function["name"]
                tools.append({"type": "function", "function": function})
            else:
                tools.append(tool)  # native declarations, e.g. web_search; never silently omit tools
    add_tools(request.get("tools", []))
    return messages, tools
