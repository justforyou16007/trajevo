"""Fake model server for tests and the dry run: OpenAI chat + Anthropic messages.

Scripted student/strong policy (shared by both protocols, see ``decide``):
- no tools: auxiliary call -> short title
- the newest user text asks to summarize -> compaction summary
- last message is a tool result -> "Finished."
- a follow-up user message in a running conversation -> write followup_<n>.txt
- otherwise -> a write_file tool call; LONG tasks first write notes.txt, the final file is
  result.txt whose content is "done" (MODE: pass in the system prompt) or "wrong".

Simulated user (chat endpoint, system prompt is skills/exec-reference/sim_contract.md + user_sim.md):
user_sim.md lines ``SAY: <text>`` are spoken in order, one per agent reply; afterwards it answers
the done marker. ``REPEAT: <text>`` never finishes (turn-limit tests).

Streaming responses split text and tool arguments across chunks to exercise reassembly.
"""

from __future__ import annotations

import argparse
import json
import re
from typing import Any

from aiohttp import web

SIM_PHRASE = "你在扮演一位真实的用户"
SUMMARY = "SUMMARY: wrote notes.txt for the first half of the task"
REQUESTS = web.AppKey("requests", list)


def _text(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type", "text") == "text")
    return str(content or "")


# --- policy over a protocol-neutral view --------------------------------------------------


_FILTERED: set[str] = set()


def _sim_reply(system: str, transcript: str) -> str:
    """``FILTERED: once`` in the script: the first request for each reply comes back empty, as
    from a content filter; ``FILTERED: always``: every one does."""
    filtered = re.search(r"^FILTERED: (once|always)$", system, re.M)
    if filtered and (filtered.group(1) == "always" or transcript not in _FILTERED):
        _FILTERED.add(transcript)
        return ""
    student_replies = transcript.count("### assistant")
    repeat = re.search(r"^REPEAT: (.+)$", system, re.M)
    if repeat:
        return repeat.group(1)
    lines = re.findall(r"^SAY: (.+)$", system, re.M)
    marker = re.search(r"结束标记：(\S+)", system)
    done = marker.group(1) if marker else "[DONE]"
    return lines[student_replies - 1] if 0 < student_replies <= len(lines) else f"Thanks, that's all. {done}"


def decide(system: str, turns: list[dict[str, Any]], has_tools: bool) -> dict[str, Any]:
    """turns: [{"role": user|assistant|tool, "text": str}] -> {"text"} or {"tool": (path, content)}"""
    if not has_tools:
        return {"text": "Fake title"}
    last = turns[-1]
    if last["role"] == "tool":
        return {"text": "Finished."}
    user_text = last["text"]
    if "summarize the conversation" in user_text.lower():
        return {"text": SUMMARY}
    if any(t["role"] == "assistant" for t in turns):  # follow-up from the (simulated) user
        n = sum(1 for t in turns if t["role"] == "user")
        return {"tool": (f"followup_{n}.txt", user_text)}
    if "LONG" in user_text and "Summary of previous work" not in user_text:
        return {"tool": ("notes.txt", "step one")}
    return {"tool": ("result.txt", "done" if "MODE: pass" in system else "wrong")}


# --- OpenAI chat ----------------------------------------------------------------------------


def _chat_message(body: dict[str, Any]) -> dict[str, Any]:
    messages = body["messages"]
    system = next((_text(m["content"]) for m in messages if m["role"] == "system"), "")
    if SIM_PHRASE in system:
        return {"role": "assistant", "content": _sim_reply(system, _text(messages[-1]["content"]))}
    turns = [{"role": m["role"], "text": _text(m.get("content"))} for m in messages if m["role"] != "system"]
    action = decide(system, turns, bool(body.get("tools")))
    if "text" in action:
        return {"role": "assistant", "content": action["text"]}
    path, content = action["tool"]
    args = json.dumps({"path": path, "content": content})
    return {
        "role": "assistant",
        "content": None,
        "reasoning_content": f"I should write {path}.",
        "tool_calls": [{"id": f"call_{len(messages)}", "type": "function",
                        "function": {"name": "write_file", "arguments": args}}],
    }


def _chat_chunks(message: dict[str, Any], model: str) -> list[dict[str, Any]]:
    base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk", "model": model}
    out = [{**base, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
    if message.get("reasoning_content"):
        out.append({**base, "choices": [{"index": 0, "delta": {"reasoning_content": message["reasoning_content"]}}]})
    if message.get("content"):
        text = message["content"]
        half = len(text) // 2
        for piece in (text[:half], text[half:]):
            out.append({**base, "choices": [{"index": 0, "delta": {"content": piece}}]})
    for i, call in enumerate(message.get("tool_calls") or []):
        args = call["function"]["arguments"]
        half = len(args) // 2
        first = {"index": i, "id": call["id"], "type": "function",
                 "function": {"name": call["function"]["name"], "arguments": args[:half]}}
        out.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [first]}}]})
        out.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{"index": i, "function": {"arguments": args[half:]}}]}}]})
    finish = "tool_calls" if message.get("tool_calls") else "stop"
    out.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    return out


async def chat(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    request.app[REQUESTS].append({"protocol": "openai_chat", "headers": dict(request.headers), "body": body})
    message = _chat_message(body)
    model = body.get("model", "fake")
    if body.get("stream"):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for chunk in _chat_chunks(message, model):
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response
    finish = "tool_calls" if message.get("tool_calls") else "stop" if message.get("content") != "" else "content_filter"
    return web.json_response({
        "id": "chatcmpl-fake", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


# --- Anthropic messages -------------------------------------------------------------------


def _anthropic_turns(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    turns = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list) and any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
            turns.append({"role": "tool", "text": ""})
        else:
            turns.append({"role": m["role"], "text": _text(content)})
    return turns


def _anthropic_blocks(body: dict[str, Any]) -> list[dict[str, Any]]:
    system = _text(body.get("system"))
    messages = body["messages"]
    action = decide(system, _anthropic_turns(messages), bool(body.get("tools")))
    if "text" in action:
        return [{"type": "text", "text": action["text"]}]
    path, content = action["tool"]
    return [
        {"type": "thinking", "thinking": f"I should write {path}."},
        {"type": "tool_use", "id": f"toolu_{len(messages)}", "name": "write_file",
         "input": {"path": path, "content": content}},
    ]


def _anthropic_events(blocks: list[dict[str, Any]], model: str) -> list[tuple[str, dict[str, Any]]]:
    stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    start = {"type": "message_start", "message": {"id": "msg_fake", "type": "message", "role": "assistant",
             "model": model, "content": [], "stop_reason": None, "usage": {"input_tokens": 3, "output_tokens": 1}}}
    events = [("message_start", start), ("message_start", start)]  # duplicated, as seen with some proxies
    for i, block in enumerate(blocks):
        if block["type"] == "text":
            events.append(("content_block_start", {"type": "content_block_start", "index": i,
                                                   "content_block": {"type": "text", "text": ""}}))
            text = block["text"]
            for piece in (text[: len(text) // 2], text[len(text) // 2 :]):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "text_delta", "text": piece}}))
        elif block["type"] == "thinking":
            events.append(("content_block_start", {"type": "content_block_start", "index": i,
                                                   "content_block": {"type": "thinking", "thinking": ""}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                   "delta": {"type": "thinking_delta", "thinking": block["thinking"]}}))
        else:
            events.append(("content_block_start", {"type": "content_block_start", "index": i,
                                                   "content_block": {"type": "tool_use", "id": block["id"],
                                                                     "name": block["name"], "input": {}}}))
            raw = json.dumps(block["input"])
            for piece in (raw[: len(raw) // 2], raw[len(raw) // 2 :]):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": i,
                                                       "delta": {"type": "input_json_delta", "partial_json": piece}}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": i}))
    events.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop},
                                     "usage": {"output_tokens": 7}}))
    events.append(("message_stop", {"type": "message_stop"}))
    return events


async def messages(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    request.app[REQUESTS].append({"protocol": "anthropic", "headers": dict(request.headers), "body": body})
    blocks = _anthropic_blocks(body)
    model = body.get("model", "fake")
    if body.get("stream"):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for name, data in _anthropic_events(blocks, model):
            await response.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        await response.write_eof()
        return response
    stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    return web.json_response({"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                              "content": blocks, "stop_reason": stop,
                              "usage": {"input_tokens": 3, "output_tokens": 7}})


def make_app() -> web.Application:
    app = web.Application()
    app[REQUESTS] = []
    app.router.add_post("/v1/chat/completions", chat)
    app.router.add_post("/v1/messages", messages)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8199)
    web.run_app(make_app(), host="127.0.0.1", port=parser.parse_args().port)
