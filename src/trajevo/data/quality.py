"""Structural quality gate over the run's exported training records.

The judging itself is already decided before export: a record only exists for a try that the
verifier passed, and `trajectory()` already rejects broken recordings, credentials and source
labels. This gate is the last layer, over the records about to be written to `trajectories.jsonl`
and `sft.jsonl`. It catches what none of the earlier checks look at: the shape of the `messages`
themselves, and — for the operator (`import`) line — the main + subagent structure its whole value
depends on.

Hard rules drop the record (they mean the reconstruction produced something a trainer cannot
consume). Soft rules only warn: they may be legitimate, so they are reported and left in.

The rules mirror `check_dataset.py` from the AscendOpGenSFT distillation pilot, adapted to
TrajEvo's record shape (`{"id", "meta", "segments": [{"kind", "messages", "tools", ...}]}`).
"""
from __future__ import annotations

import re
from typing import Any

from trajevo.data.records import _block_text

ROLES = ("system", "user", "assistant", "tool")
SUBAGENT_TOOL_NAMES = {"Agent", "Task"}

# S1: a final assistant turn that still reads as a failure (a near-miss, worth a manual look).
FAILURE_HINTS = re.compile(
    r"(?:traceback|exception\s+occurred|fatal\s+error|<error>|<tool_use_error>|"
    r"exit code\s*[1-9]\d*|errno\s*[1-9]\d*|command not found)",
    re.I,
)
# S2: a tool result that ran into a token or context limit.
TOKEN_LIMIT_HINTS = re.compile(
    r"(?:max_tokens|maximum\s+(?:context|tokens?)|context\s+length|prompt\s+too\s+long|"
    r"输入过长|超过\s*(?:token|上下文)|"
    r"context\s+window|exceeds?\s+(?:the\s+)?(?:token|context))",
    re.I,
)
# S3: a subagent call whose result reads as a failure.
SUBAGENT_FAIL_HINTS = re.compile(
    r"(?:agent\s+(?:failed|error)|task\s+failed|sub-?agent\s+(?:returned?\s+no|did\s+not\s+(?:return|complete))|"
    r"<tool_use_error>|no\s+result\s+(?:from|returned))",
    re.I,
)


def _message_text(message: dict[str, Any]) -> str:
    """A message's scannable text: its content plus any tool-call arguments."""
    parts = [_block_text(message.get("content"))]
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        if not isinstance(fn, dict):
            continue
        args = fn.get("arguments")
        if isinstance(args, str):
            parts.append(args)
    return "\n".join(part for part in parts if part)


def check_segment(messages: Any, compaction_markers: list[str],
                  kind: str | None = None) -> tuple[list[str], list[str]]:
    """Hard (errors) and soft (warnings) findings about one segment's messages.

    ``kind == "main"`` additionally applies R1-R3 (minimum sample shape, from `check_dataset.py`):
    at least three messages, the first a non-empty ``system``, the second a ``user``. Subagent /
    continuation / compaction segments are reconstructed in their own context and need not open
    with ``system``, so they skip R1-R3.
    """
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(messages, list) or not messages:
        return [f"messages 缺失或为空（实际 {type(messages).__name__}）"], []

    tool_call_ids: set[str] = set()
    subagent_call_ids: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            errors.append("E2 message 不是 dict")
            continue
        role = message.get("role")
        if role not in ROLES:
            errors.append(f"E2 role={role!r} 非法")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    errors.append("E4 assistant tool_calls 项不是 dict")
                    continue
                cid = call.get("id")
                if cid is None:
                    errors.append("E4 assistant tool_call 缺 id")
                else:
                    tool_call_ids.add(cid)
                fn = call.get("function")
                if not isinstance(fn, dict) or not fn.get("name"):
                    errors.append("E4 assistant tool_call 缺 function.name")
                elif fn.get("name") in SUBAGENT_TOOL_NAMES and cid is not None:
                    subagent_call_ids.add(cid)

    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if index == 0 and role == "tool":
            errors.append("E7 首条消息是 tool 结果")
        if role == "tool":
            cid = message.get("tool_call_id")
            if not cid:
                errors.append("E3 tool 消息缺 tool_call_id")
            elif cid not in tool_call_ids:
                errors.append(f"E3 tool 结果 {cid!r} 无对应 tool_call")
            text = _message_text(message)
            if TOKEN_LIMIT_HINTS.search(text):
                warnings.append("W4 tool 结果命中 token/上下文超限信号")
            if cid in subagent_call_ids and SUBAGENT_FAIL_HINTS.search(text):
                warnings.append("W5 子 agent 调用结果命中失败信号")
        if index + 1 < len(messages):
            nxt = messages[index + 1]
            nxt_role = nxt.get("role") if isinstance(nxt, dict) else None
            if role == "assistant" and nxt_role == "assistant":
                errors.append(f"E6 位置 {index}/{index + 1} 连续两条 assistant")
            # Only a user turn must be answered. A tool result may be followed by another tool
            # (one assistant turn carrying several tool_calls) or by a user message (an Anthropic
            # turn's trailing text after its tool results), so tool adjacency is not constrained.
            if role == "user" and nxt_role != "assistant":
                errors.append(f"E7 位置 {index} 是 user，后应跟 assistant（实为 {nxt_role!r}）")

    last = messages[-1] if isinstance(messages[-1], dict) else {}
    if last.get("role") != "assistant":
        errors.append(f"E5 最后一条 role={last.get('role')!r}，应为 assistant")

    first = messages[0] if isinstance(messages[0], dict) else {}
    if kind == "main":
        # R1-R3: the minimum shape a main-segment sample must have before a trainer can consume it.
        if len(messages) < 3:
            errors.append(f"R1 消息数 {len(messages)} < 3，无法构成最小训练样本（system+user+assistant）")
        if first.get("role") != "system":
            errors.append(f"R2 第一条 role={first.get('role')!r}，应为 'system'")
        elif not _block_text(first.get("content")).strip():
            errors.append("R2 第一条 system 的 content 为空")
        second = messages[1] if len(messages) > 1 and isinstance(messages[1], dict) else {}
        if second.get("role") != "user":
            errors.append(f"R3 第二条 role={second.get('role')!r}，应为 'user'")
    elif first.get("role") != "system":
        warnings.append("W1 首条非 system（协议相关，仅提示）")
    whole = "\n".join(_message_text(m) for m in messages if isinstance(m, dict))
    for marker in compaction_markers:
        if marker and marker in whole:
            warnings.append("W2 文本含 compaction marker（保留段，仅提示）")
            break
    if last.get("role") == "assistant":
        matched = FAILURE_HINTS.search(_message_text(last))
        if matched:
            warnings.append(f"W3 最后 assistant 命中失败关键词 {matched.group(0)!r}")

    return errors, warnings


def _subagent_count(record: dict[str, Any]) -> int:
    return sum(1 for segment in record.get("segments") or []
               if isinstance(segment, dict) and segment.get("kind") == "subagent")


def check_record(record: dict[str, Any], import_directions: set[str],
                 compaction_markers: list[str]) -> tuple[list[str], list[str]]:
    """Hard and soft findings about one record, across all its segments."""
    errors: list[str] = []
    warnings: list[str] = []
    segments = record.get("segments")
    if not isinstance(segments, list):
        return [f"segments 缺失或非 list（实际 {type(segments).__name__}）"], []
    for index, segment in enumerate(segments):
        if not isinstance(segment, dict):
            errors.append(f"segment {index} 不是 dict")
            continue
        seg_errors, seg_warnings = check_segment(segment.get("messages"), compaction_markers, segment.get("kind"))
        errors.extend(f"segment {index}: {e}" for e in seg_errors)
        warnings.extend(f"segment {index}: {w}" for w in seg_warnings)
    direction = (record.get("meta") or {}).get("direction")
    if direction in import_directions:
        n_subagents = _subagent_count(record)
        if n_subagents == 0:
            errors.append("import 方向轨迹缺少 subagent 段（主 + 子双层轨迹是算子线的前提）")
        elif n_subagents > 1:
            warnings.append(f"import 方向轨迹含 {n_subagents} 个 subagent 段（D 类返工可合法产生多段，仅提示）")
    return errors, warnings


def gate(records: list[dict], import_directions: set[str], config: Any) -> tuple[list[dict], dict]:
    """Split records by the gate: keep the sound ones, report everything. Returns (kept, report)."""
    markers = list(config.export.compaction_markers)
    kept: list[dict] = []
    failed: list[dict] = []
    warned: list[dict] = []
    subagent_missing: list[str] = []
    subagent_multiple: list[dict] = []
    for record in records:
        meta = record.get("meta") or {}
        errors, warnings = check_record(record, import_directions, markers)
        entry = {"task": meta.get("task"), "direction": meta.get("direction"), "id": record.get("id")}
        if meta.get("direction") in import_directions:
            n_subagents = _subagent_count(record)
            if n_subagents == 0:
                subagent_missing.append(meta.get("task"))
            elif n_subagents > 1:
                subagent_multiple.append({"task": meta.get("task"), "n_subagents": n_subagents})
        if errors:
            failed.append({**entry, "errors": errors})
        else:
            kept.append(record)
            if warnings:
                warned.append({**entry, "warnings": warnings})
    report = {
        "enabled": True,
        "checked": len(records),
        "kept": len(kept),
        "dropped": len(failed),
        "warned": len(warned),
        "failed": failed,
        "warned_records": warned,
        "subagent_missing": subagent_missing,
        "subagent_multiple": subagent_multiple,
    }
    return kept, report


def check_export(store: Any, config: Any) -> dict:
    """Run the gates over a run's current records without rewriting its export (for `trajevo
    check-export`): the structural gate, then the field-format gate when enabled, in the order the
    export applies them, honouring the same switches."""
    from trajevo.data.export import collect
    records, _rollouts, rejected, _problems, _good = collect(store, config, final=True)
    import_directions = {d["id"] for d in store.directions() if d.get("source") == "import"}
    if config.export.quality_gate:
        records, quality_report = gate(records, import_directions, config)
    else:
        quality_report = None
    if config.export.template_gate:
        from trajevo.data import template
        _kept, template_report = template.gate(records)
    else:
        template_report = None
    return {"quality": quality_report, "template": template_report, "filtered_at_collect": dict(rejected)}
