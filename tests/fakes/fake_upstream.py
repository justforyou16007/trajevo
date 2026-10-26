"""Fake OpenAI-compatible chat server used by tests and the dry run.

Scripted policy (see fake_cli.py for the harness side):
- no tools: auxiliary call -> short title
- last user message asks to summarize -> compaction summary
- last message is a tool result -> "Finished."
- otherwise -> a write_file tool call; LONG tasks first write notes.txt, the final file is
  result.txt whose content is "done" (MODE: pass in the system prompt) or "wrong".
Streaming responses split the tool-call arguments across chunks to exercise reassembly.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from aiohttp import web

SUMMARY = "SUMMARY: wrote notes.txt for the first half"
REQUESTS = web.AppKey("requests", list)


def _text(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return str(content or "")


def decide(body: dict[str, Any]) -> dict[str, Any]:
    messages = body["messages"]
    system = next((_text(m["content"]) for m in messages if m["role"] == "system"), "")
    last = messages[-1]
    if not body.get("tools"):
        return {"role": "assistant", "content": "Fake title"}
    if last["role"] == "tool":
        return {"role": "assistant", "content": "Finished."}
    user_text = _text(last.get("content"))
    if "summarize the conversation" in user_text.lower():
        return {"role": "assistant", "content": SUMMARY}
    if "LONG" in user_text and "Summary of previous work" not in user_text:
        path, content = "notes.txt", "step one"
    else:
        path, content = "result.txt", "done" if "MODE: pass" in system else "wrong"
    args = json.dumps({"path": path, "content": content})
    return {
        "role": "assistant",
        "content": None,
        "reasoning_content": f"I should write {path}.",
        "tool_calls": [{"id": f"call_{len(messages)}", "type": "function", "function": {"name": "write_file", "arguments": args}}],
    }


def _chunks(message: dict[str, Any], model: str) -> list[dict[str, Any]]:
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
        first = {"index": i, "id": call["id"], "type": "function", "function": {"name": call["function"]["name"], "arguments": args[:half]}}
        second = {"index": i, "function": {"arguments": args[half:]}}
        out.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [first]}}]})
        out.append({**base, "choices": [{"index": 0, "delta": {"tool_calls": [second]}}]})
    finish = "tool_calls" if message.get("tool_calls") else "stop"
    out.append({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
    return out


async def chat(request: web.Request) -> web.StreamResponse:
    body = await request.json()
    request.app[REQUESTS].append(body)
    message = decide(body)
    model = body.get("model", "fake")
    if body.get("stream"):
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for chunk in _chunks(message, model):
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response
    finish = "tool_calls" if message.get("tool_calls") else "stop"
    return web.json_response(
        {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )


def make_app() -> web.Application:
    app = web.Application()
    app[REQUESTS] = []
    app.router.add_post("/v1/chat/completions", chat)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8199)
    web.run_app(make_app(), host="127.0.0.1", port=parser.parse_args().port)
