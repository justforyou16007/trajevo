"""Anthropic Messages API: stream reassembly (gateway) and normalisation (trace).

Logs keep the native Anthropic shape. ``normalize_*`` turns it into the internal OpenAI-chat
style used by trajectory linking, issue checks and export; it is the only conversion point.
"""

from __future__ import annotations

import json
from typing import Any

FINISH_MAP = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
}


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
    """A user turn may carry tool results and text; tool results become ``tool`` messages."""
    if isinstance(content, str) or content is None:
        return [{"role": "user", "content": content or ""}]
    out: list[dict[str, Any]] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            out.append({"role": "user", "content": "\n".join(pending)})
            pending.clear()

    for block in content:
        if not isinstance(block, dict):
            pending.append(str(block))
        elif block.get("type") == "tool_result":
            flush()
            out.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                        "content": _block_text(block.get("content"))})
        elif block.get("type") == "text":
            pending.append(str(block.get("text", "")))
        elif block.get("type") == "image":
            pending.append("[image]")
    flush()
    return out or [{"role": "user", "content": ""}]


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
