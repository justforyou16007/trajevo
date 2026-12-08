"""Anthropic protocol: stream reassembly, normalisation, and its use in trajectories."""

from __future__ import annotations

import json
from pathlib import Path

from trajevo.data.records import anthropic_response_record, assemble_anthropic_stream, normalize_assistant, normalize_finish, normalize_request
from trajevo.data.trajectory import MAIN, build_segments, call_stats, render_transcript, response_issues, load_calls


def _sse(events: list[dict]) -> str:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


START = {"type": "message_start", "message": {"role": "assistant", "content": [], "usage": {"input_tokens": 5}}}


def test_stream_with_text_tool_use_thinking_and_duplicate_start() -> None:
    raw = _sse([
        START, START,
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "plan"}},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hel"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "lo"}},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "tu1", "name": "sh", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"cmd": '}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '"ls"}'}},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    ])
    result = assemble_anthropic_stream(raw)
    blocks = result["message"]["content"]
    assert [b["type"] for b in blocks] == ["thinking", "text", "tool_use"]
    assert blocks[1]["text"] == "Hello" and blocks[2]["input"] == {"cmd": "ls"}
    assert result["finish_reason"] == "tool_use" and result["usage"] == {"input_tokens": 5, "output_tokens": 9}
    message = normalize_assistant(blocks)
    assert message["content"] == "Hello" and message["reasoning_content"] == "plan"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"cmd": "ls"}


def test_stream_error_bad_partial_json_and_empty() -> None:
    raw = _sse([
        START,
        {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t", "name": "sh", "input": {}}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"cmd": "l'}},
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    ])
    result = assemble_anthropic_stream(raw)
    assert result["error"]["type"] == "overloaded_error"
    assert result["message"]["content"][0]["input"] == '{"cmd": "l'  # kept raw, flagged later
    assert assemble_anthropic_stream("")["message"] is None


def test_non_stream_records() -> None:
    body = {"type": "message", "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {"output_tokens": 1}}
    record = anthropic_response_record(False, json.dumps(body))
    assert record["message"]["content"][0]["text"] == "hi" and record["finish_reason"] == "end_turn"
    error = anthropic_response_record(False, json.dumps({"type": "error", "error": {"message": "bad"}}))
    assert error["message"] is None and error["error"] == {"message": "bad"}
    assert anthropic_response_record(False, "not json")["message"] is None


def test_normalize_request_orders_tools_before_trailing_text() -> None:
    # Text before a tool_result still lands after the tool, per OpenAI's chat schema
    # (tool messages immediately follow the assistant's tool_calls).
    request = {
        "system": "top",
        "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "ls"}}]},
            {"role": "user", "content": [{"type": "text", "text": "note"},
                                         {"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}]},
        ],
    }
    messages, _ = normalize_request(request)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "user"]
    assert messages[3] == {"role": "tool", "tool_call_id": "t1", "content": "a.py"}
    assert messages[4]["content"] == "note"


def test_normalize_request_splits_tool_results_and_maps_tools() -> None:
    request = {
        "system": [{"type": "text", "text": "You are claude-code."}],
        "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}}],
        "messages": [
            {"role": "user", "content": "fix it"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"},
                                              {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "ls"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "a.py"}]},
                                         {"type": "text", "text": "<system-reminder>x</system-reminder>"}]},
        ],
    }
    messages, tools = normalize_request(request)
    assert [m["role"] for m in messages] == ["system", "user", "assistant", "tool", "user"]
    assert messages[3] == {"role": "tool", "tool_call_id": "t1", "content": "a.py"}
    assert tools == [{"type": "function", "function": {"name": "Bash", "description": "run", "parameters": {"type": "object"}}}]
    assert normalize_finish("max_tokens") == "length" and normalize_finish("end_turn") == "stop" and normalize_finish(None) is None


def _entry(seq: int, messages: list, response_content: list | None, stop: str | None = "end_turn",
           tools: bool = True, kind: str = "agent", usage: dict | None = None, ts: float | None = None) -> dict:
    request = {"system": "harness", "messages": messages, **({"tools": [{"name": "Bash", "input_schema": {}}]} if tools else {})}
    response = {"message": {"role": "assistant", "content": response_content} if response_content is not None else None,
                "finish_reason": stop, "usage": usage or {"output_tokens": 3}}
    return {"seq": seq, "ts": ts if ts is not None else float(seq), "kind": kind, "protocol": "anthropic", "status": 200,
            "stream": True, "request": request, "response": response}


def _write(path: Path, entries: list[dict]) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


def test_anthropic_chain_links_and_exports_like_chat(tmp_path: Path) -> None:
    call = [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"cmd": "ls"}}]
    log = _write(tmp_path / "g.jsonl", [
        _entry(0, [{"role": "user", "content": "task"}], call, "tool_use"),
        _entry(1, [{"role": "user", "content": "task"}, {"role": "assistant", "content": call},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py"}]}],
               [{"type": "text", "text": "done"}]),
        {"seq": 2, "ts": 2.0, "kind": "agent", "protocol": "other", "status": 200, "path": "v1/messages/count_tokens",
         "request": {"messages": []}, "response": {"message": None}},
    ])
    segments = build_segments(log, ["summarize the conversation"])
    assert [s.kind for s in segments] == [MAIN] and segments[0].n_calls == 2
    assert segments[0].messages[0]["role"] == "system" and segments[0].messages[-1]["content"] == "done"
    assert segments[0].issues == ()
    stats = call_stats(log)
    assert stats["n_model_calls"] == 2 and stats["n_failed"] == 0  # count_tokens is not a model call
    assert "Bash" in render_transcript(segments)


def test_empty_content_with_output_tokens_is_an_issue_not_infra(tmp_path: Path) -> None:
    log = _write(tmp_path / "g.jsonl", [_entry(0, [{"role": "user", "content": "task"}], [], "end_turn",
                                               usage={"output_tokens": 40})])
    (call,) = load_calls(log)
    assert call.response is not None and "empty_final_response" in response_issues(call)
    stats = call_stats(log)
    assert stats["n_ok"] == 1 and stats["n_infra_failed"] == 0


def test_max_tokens_maps_to_truncated(tmp_path: Path) -> None:
    log = _write(tmp_path / "g.jsonl", [_entry(0, [{"role": "user", "content": "task"}],
                                               [{"type": "text", "text": "partial"}], "max_tokens")])
    assert "truncated" in build_segments(log, [])[0].issues


def test_system_messages_inside_the_conversation_stay_system() -> None:
    messages, _ = normalize_request({"system": "top", "messages": [
        {"role": "user", "content": [{"type": "text", "text": "the task"}]},
        {"role": "system", "content": "Available agent types: ..."},
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
    ]})
    assert [m["role"] for m in messages] == ["system", "user", "system", "assistant"]
    assert messages[2]["content"] == "Available agent types: ..."
