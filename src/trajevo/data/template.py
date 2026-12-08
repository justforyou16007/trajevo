"""The exported training format's field contract, and a gate that pins it.

TrajEvo never applies a chat template itself: the serving endpoint's tokenizer does, and the
harness sends it plain OpenAI-chat messages. Train-inference consistency therefore reduces to one
guarantee — every exported sample (`sft.jsonl`, and the `segments` of `rl_rollouts.jsonl`) has
exactly the OpenAI-chat field shape the endpoint receives: string contents, `tool_calls` as
`{"id", "type": "function", "function": {"name", "arguments"}}` with `arguments` a JSON string,
`reasoning_content` as a top-level assistant field, and `tools` as OpenAI function schemas. A
trainer can then feed a sample to the same template the endpoint uses and get the same prompt.

This complements `quality.py`, which checks the role sequence; here the fields themselves are
checked. Hard findings drop the record (no OpenAI-chat trainer can consume it); warnings only
report.
"""
from __future__ import annotations

from typing import Any

ROLES = ("system", "user", "assistant", "tool")


def check_segment(messages: Any, tools: Any) -> tuple[list[str], list[str]]:
    """Hard and soft findings about one segment's messages and tools, at the field level."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(messages, (list, tuple)):
        return [f"messages 缺失或非 list（实际 {type(messages).__name__}）"], []

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            errors.append(f"F7 位置 {index} message 不是 dict（实际 {type(message).__name__}）")
            continue
        role = message.get("role")
        content = message.get("content")
        if role in ROLES and content is not None and not isinstance(content, str):
            errors.append(f"F1 位置 {index} {role} 的 content 不是字符串（实际 {type(content).__name__}）")
        if role == "assistant":
            reasoning = message.get("reasoning_content")
            if reasoning is not None and not isinstance(reasoning, str):
                errors.append(f"F2 位置 {index} assistant 的 reasoning_content 不是字符串（实际 {type(reasoning).__name__}）")
            elif reasoning and not content and not message.get("tool_calls"):
                warnings.append(f"W1 位置 {index} assistant 只有 reasoning_content（无 content 和 tool_calls）")
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    errors.append(f"F8 位置 {index} tool_call 不是 dict（实际 {type(call).__name__}）")
                    continue
                if call.get("type") not in (None, "function"):
                    errors.append(f"F3 位置 {index} tool_call 的 type={call.get('type')!r}，应为 function")
                fn = call.get("function")
                if not isinstance(fn, dict):
                    errors.append(f"F4 位置 {index} tool_call 的 function 缺失或非 dict（实际 {type(fn).__name__}）")
                elif not isinstance(fn.get("arguments"), str):
                    errors.append(f"F4 位置 {index} tool_call 的 arguments 不是字符串（实际 "
                                  f"{type(fn.get('arguments')).__name__}）")

    if tools is not None and not isinstance(tools, (list, tuple)):
        errors.append(f"F5 tools 不是 list（实际 {type(tools).__name__}）")
    for tool in tools or []:
        if not isinstance(tool, dict):
            errors.append("F6 tool schema 项不是 dict")
            continue
        if tool.get("type") not in (None, "function"):
            errors.append(f"F6 tool schema 的 type={tool.get('type')!r}，应为 function")
        fn = tool.get("function")
        if not isinstance(fn, dict) or not fn.get("name"):
            errors.append("F6 tool schema 缺 function.name")
    return errors, warnings


def check_record(record: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Hard and soft findings about one record's fields, across all its segments."""
    errors: list[str] = []
    warnings: list[str] = []
    segments = record.get("segments")
    if not isinstance(segments, list):
        return [f"segments 缺失或非 list（实际 {type(segments).__name__}）"], []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            errors.append(f"segment {index} 不是 dict")
            continue
        seg_errors, seg_warnings = check_segment(segment.get("messages"), segment.get("tools"))
        errors.extend(f"segment {index}: {e}" for e in seg_errors)
        warnings.extend(f"segment {index}: {w}" for w in seg_warnings)
    return errors, warnings


def gate(records: list[dict]) -> tuple[list[dict], dict]:
    """Split records by the format gate: keep the consumable ones, report everything."""
    kept: list[dict] = []
    failed: list[dict] = []
    warned: list[dict] = []
    for record in records:
        meta = record.get("meta") or {}
        errors, warnings = check_record(record)
        entry = {"task": meta.get("task"), "direction": meta.get("direction"), "id": record.get("id")}
        if errors:
            failed.append({**entry, "errors": errors})
        else:
            kept.append(record)
            if warnings:
                warned.append({**entry, "warnings": warnings})
    return kept, {
        "checked": len(records), "kept": len(kept), "dropped": len(failed), "warned": len(warned),
        "failed": failed, "warned_records": warned,
    }
