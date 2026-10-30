"""Getting trajectories: run the executor for an attempt, then turn its gateway log into the
context the model actually saw, split into training segments, and judge whether the attempt
really ran (status) and is the task's conversation (turn checks).

The log holds every request the model received (system prompt, tools, full history), so the
context is reconstructed for any harness without parsing its own logs. Calls are grouped into
chains: a call joins the chain whose latest assistant response it contains (or whose previous
request it extends). This handles compaction (history replaced by a summary), sub-agents
(parallel chains), auxiliary calls, and the simulated user's own calls (kind ``sim``, never
trained on). Anthropic requests are first normalised into the OpenAI-style internal shape.

The executor (one configured command per attempt) receives the handoff dir (``{handoff}``) and
an empty result dir (``{out}``); how and where the task runs is the execution side's business.
When it exits, ``{out}`` holds ``gateway.jsonl``, ``workspace/`` (final state of the working
directory) and ``result.json`` (``{"status": "ok"|"timeout"|"error", "agent", "turns", "done",
"workdir"?}``).
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trajevo.agent import minimal_env, render_template, run_process
from trajevo.config import CliTemplate, Config, DEFAULT_UNPARSED_TOOL_CALL_PATTERNS, ExportConfig
from trajevo.generate import INSTRUCTION, MCP_SERVERS, TaskSpec, mcp_servers
from trajevo.fsutil import read_json, remove_tree, write_json

# --- Anthropic protocol -----------------------------------------------------------------------------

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


# --- reconstruction ----------------------------------------------------------------------------

MAIN, CONTINUATION, COMPACTION, SUBAGENT, AUX = "main", "continuation", "compaction", "subagent", "aux"
USERSIM = "usersim"  # calls of the simulated user (gateway kind "sim"): never trained on
TRAINABLE_KINDS = frozenset({MAIN, CONTINUATION, COMPACTION, SUBAGENT})
MODEL_PROTOCOLS = frozenset({"openai_chat", "anthropic"})
UNSUPPORTED_PROTOCOLS = frozenset({"openai_responses"})
GOOD_FINISH = frozenset({None, "stop", "tool_calls"})
MIN_SUMMARY_CHARS = 20  # shorter "summaries" are too generic to identify a continuation

_WS = re.compile(r"\s+")
# Raw tool-call text that the server's parser failed to turn into ``tool_calls``: the
# patterns are model-family specific and come from environment.unparsed_tool_call_patterns.
DEFAULT_UNPARSED = re.compile("|".join(f"(?:{p})" for p in DEFAULT_UNPARSED_TOOL_CALL_PATTERNS))


def unparsed_pattern(patterns: list[str]) -> re.Pattern[str] | None:
    return re.compile("|".join(f"(?:{p})" for p in patterns)) if patterns else None
# Serving-side failures: proxy auth / routing (401, 403, 404, 407), timeouts, rate limits, 5xx.
# Other 4xx (400, 413, 422 …) are problems of the request the agent made.
_INFRA_STATUSES = frozenset({None, 401, 403, 404, 407, 408, 429}) | frozenset(range(500, 600))


@dataclass(frozen=True)
class Call:
    seq: int
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    response: dict[str, Any] | None  # None when the call failed (upstream error, bad status)
    finish_reason: str | None = None
    streamed: bool = False
    kind: str = "agent"  # gateway kind: agent (the model being recorded) / sim (simulated user)
    model: str | None = None  # the model that served the call (as sent upstream)
    unsupported: tuple[str, ...] = ()  # content block types the internal shape cannot represent


@dataclass
class _Chain:
    calls: list[Call] = field(default_factory=list)


@dataclass(frozen=True)
class Segment:
    index: int
    kind: str
    compacted: bool  # chain ended with an in-place compaction call
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    first_seq: int
    last_seq: int
    n_calls: int
    issues: tuple[str, ...] = ()  # reasons this segment must not be trained on
    model: str | None = None  # the model that served the segment's final call


def text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text") or part.get("content") or ""))
            else:
                parts.append(str(part))
        return "\n".join(p for p in parts if p)
    return str(content)


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


def _canonical_args(arguments: Any) -> str:
    if isinstance(arguments, str):
        try:
            return json.dumps(json.loads(arguments), sort_keys=True, ensure_ascii=False)
        except json.JSONDecodeError:
            return _norm(arguments)
    return json.dumps(arguments, sort_keys=True, ensure_ascii=False)


def signature(message: dict[str, Any] | None) -> tuple[str, tuple[tuple[str, str], ...]] | None:
    """Identity of an assistant message. Tool calls dominate because harnesses rarely rewrite them."""
    if not message:
        return None
    calls = tuple(
        ((tc.get("function") or {}).get("name", ""), _canonical_args((tc.get("function") or {}).get("arguments", "")))
        for tc in message.get("tool_calls") or []
    )
    if calls:
        return ("", calls)
    text = _norm(text_of(message.get("content")))
    return (text, ()) if text else None


def _call_ids(message: dict[str, Any] | None) -> tuple[str, ...]:
    return tuple(str(tc.get("id")) for tc in (message or {}).get("tool_calls") or [] if tc.get("id"))


def _entry_ok(entry: dict[str, Any]) -> bool:
    response = entry.get("response") or {}
    return (
        entry.get("status") in (None, 200)
        and not entry.get("error")
        and not entry.get("client_disconnected")
        and not response.get("error")
        and response.get("message") is not None
    )


LogPaths = Path | list[Path] | tuple[Path, ...]


def _paths(logs: LogPaths) -> list[Path]:
    return [logs] if isinstance(logs, Path) else list(logs)


def _read_log(path: Path) -> tuple[list[dict[str, Any]], int]:
    """(entries, number of unreadable lines) — a gateway killed mid-append leaves a partial line."""
    entries, bad = [], 0
    if not path.exists():
        return entries, bad
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                bad += 1
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                bad += 1
    return entries, bad


def corrupt_lines(logs: LogPaths) -> int:
    return sum(_read_log(path)[1] for path in _paths(logs))


def load_entries(logs: LogPaths) -> list[dict[str, Any]]:
    """Entries of several gateway logs merged in time order (e.g. student log + local sim log)."""
    merged = []
    for index, path in enumerate(_paths(logs)):
        for entry in _read_log(path)[0]:
            merged.append((float(entry.get("ts") or 0), index, int(entry.get("seq") or 0), entry))
    merged.sort(key=lambda item: item[:3])
    return [entry for *_, entry in merged]


def _normalize(entry: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, str | None] | None:
    """(messages, tools, response message, finish reason) in the internal shape, or None."""
    request = entry.get("request") or {}
    response = entry.get("response") or {}
    if entry.get("protocol") == "anthropic":
        if not isinstance(request.get("messages"), list):
            return None
        messages, tools = normalize_request(request)
        raw = response.get("message")
        message = normalize_assistant(raw.get("content")) if isinstance(raw, dict) else None
        return messages, tools, message, normalize_finish(response.get("finish_reason"))
    messages = request.get("messages")
    if not isinstance(messages, list):
        return None
    return messages, list(request.get("tools") or ()), response.get("message"), response.get("finish_reason")


KNOWN_BLOCKS = frozenset({"text", "tool_use", "tool_result", "thinking", "redacted_thinking", "image"})


def _unsupported_blocks(entry: dict[str, Any]) -> tuple[str, ...]:
    """Anthropic block types dropped by the normalisation (e.g. server-side web search): a
    segment holding them would show answers without the steps that produced them."""
    if entry.get("protocol") != "anthropic":
        return ()
    contents = [m.get("content") for m in (entry.get("request") or {}).get("messages") or [] if isinstance(m, dict)]
    contents.append(((entry.get("response") or {}).get("message") or {}).get("content"))
    found = {str(block.get("type")) for content in contents if isinstance(content, list)
             for block in content if isinstance(block, dict) and block.get("type") not in KNOWN_BLOCKS}
    return tuple(sorted(found))


def load_calls(logs: LogPaths) -> list[Call]:
    calls = []
    for entry in load_entries(logs):
        if entry.get("protocol") not in MODEL_PROTOCOLS:
            continue
        normalized = _normalize(entry)
        if normalized is None:
            continue
        messages, tools, message, finish = normalized
        ok = _entry_ok(entry)
        calls.append(
            Call(
                seq=len(calls),
                messages=tuple(messages),
                tools=tuple(tools),
                response=message if ok else None,
                finish_reason=finish if ok else None,
                streamed=bool(entry.get("stream")),
                kind=str(entry.get("kind") or "agent"),
                model=(entry.get("request") or {}).get("model"),
                unsupported=_unsupported_blocks(entry),
            )
        )
    return calls


def _infra_failure(entry: dict[str, Any]) -> bool:
    """A failed call caused by the serving side (5xx, connection, stream error), not by the request."""
    if _entry_ok(entry):
        return False
    if entry.get("error") or (entry.get("response") or {}).get("error"):
        return True
    status = entry.get("status")
    return status in _INFRA_STATUSES or status == 200  # 200 without a message: broken response


def call_stats(logs: LogPaths, kinds: tuple[str, ...] = ("agent",)) -> dict[str, Any]:
    """Counts over the model calls of the given kinds, used to tell infra failures from agent ones.

    Only model calls count (``count_tokens`` and other side requests are ignored). 4xx responses
    (e.g. a prompt longer than --max-model-len) are request problems: failed calls of the agent,
    not infrastructure failures.
    """
    entries = [e for e in load_entries(logs) if str(e.get("kind") or "agent") in kinds]
    model = [e for e in entries if e.get("protocol") in MODEL_PROTOCOLS]
    failed = [e for e in model if not _entry_ok(e)]
    completed = [e for e in model if not e.get("client_disconnected")]
    return {
        "n_logged": len(entries),
        "n_model_calls": len(model),
        "n_ok": sum(_entry_ok(e) for e in model),
        "n_failed": len(failed),
        "n_infra_failed": sum(_infra_failure(e) for e in model),
        "unsupported_protocols": sorted({str(e.get("protocol")) for e in entries} & UNSUPPORTED_PROTOCOLS),
        "last_failed": bool(model) and not _entry_ok(model[-1]),
        "last_infra_failed": bool(model) and _infra_failure(model[-1]),
        # the same, ignoring calls the client abandoned (e.g. killed at the end of its budget)
        "last_completed_infra_failed": bool(completed) and _infra_failure(completed[-1]),
        "last_error": next((e.get("error") or e.get("status") for e in reversed(failed)), None),
        "n_blocked": sum(e.get("protocol") == "blocked" for e in entries),
    }


def _new_user_text(call: Call) -> str:
    """Instructions added after the model's last turn (assistant or tool), i.e. the new request."""
    tail: list[str] = []
    for message in reversed(call.messages):
        if message.get("role") in ("assistant", "tool"):
            break
        if message.get("role") in ("user", "system", "developer"):
            tail.append(text_of(message.get("content")))
    return "\n".join(reversed(tail)).lower()


def _has_history(call: Call) -> bool:
    return any(m.get("role") in ("assistant", "tool") for m in call.messages)


def is_compaction_call(call: Call, markers: list[str]) -> bool:
    """Candidate compaction request. Without history (a standalone call that receives the
    flattened conversation as text) it is only confirmed once a later chain starts from its
    summary; see ``build_segments``."""
    if not _has_history(call) and call.tools:
        # A fresh tool-using conversation is a task, not a compaction request, whatever it says.
        return False
    text = _new_user_text(call)
    return any(marker.lower() in text for marker in markers)


def _link_score(chain: _Chain, call: Call, markers: list[str]) -> int:
    """How strongly ``call`` continues ``chain`` (0 = not at all)."""
    last = chain.calls[-1]
    # A tool-less side call (title, topic, …) may quote the conversation but is not part of it.
    if not call.tools and any(c.tools for c in chain.calls) and not is_compaction_call(call, markers):
        return 0
    sig = signature(last.response)
    if sig is not None:
        assistants = [m for m in call.messages if m.get("role") == "assistant"]
        if assistants and signature(assistants[-1]) == sig:
            ids = _call_ids(last.response)
            return 4 if ids and _call_ids(assistants[-1]) == ids else 3
        if any(signature(m) == sig for m in assistants):
            return 2
    # Retry / failed call: same history re-sent, possibly extended.
    n = len(last.messages)
    if n > 0 and len(call.messages) >= n and call.messages[:n] == last.messages:
        return 1
    return 0


def _group(kind: str) -> str:
    return "sim" if kind == "sim" else "agent"


def build_chains(calls: list[Call], markers: list[str]) -> list[_Chain]:
    chains: list[_Chain] = []
    for call in calls:
        candidates = [c for c in chains if _group(c.calls[0].kind) == _group(call.kind)]
        scored = [(_link_score(chain, call, markers), chain.calls[-1].seq, chain) for chain in candidates]
        best = max((s for s in scored if s[0] > 0), key=lambda s: (s[0], s[1]), default=None)
        if best is None:
            target = _Chain()
            chains.append(target)
        else:
            target = best[2]
        target.calls.append(call)
    return sorted(chains, key=lambda c: c.calls[0].seq)


def _contains_summary(call: Call, summaries: list[str]) -> bool:
    if not summaries:
        return False
    haystack = _norm(" ".join(text_of(m.get("content")) for m in call.messages))
    return any(s in haystack for s in summaries)


def _final_call(chain: _Chain) -> Call | None:
    for call in reversed(chain.calls):
        if call.response is not None:
            return call
    return None


def _clean_message(message: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in message.items() if v is not None}


def _message_issues(message: dict[str, Any], unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED) -> list[str]:
    issues = []
    content = text_of(message.get("content"))
    if not message.get("tool_calls") and unparsed is not None and unparsed.search(content):
        issues.append("unparsed_tool_call")
    for tc in message.get("tool_calls") or []:
        arguments = (tc.get("function") or {}).get("arguments")
        if isinstance(arguments, str):
            try:
                json.loads(arguments or "{}")
            except json.JSONDecodeError:
                issues.append("invalid_tool_arguments")
                break
    return issues


def response_issues(call: Call, unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED) -> tuple[str, ...]:
    response = call.response or {}
    issues = []
    if not text_of(response.get("content")).strip() and not response.get("tool_calls"):
        issues.append("empty_final_response")
    if call.finish_reason == "length":
        issues.append("truncated")
    elif call.finish_reason is None and call.streamed:
        issues.append("stream_without_finish")
    elif call.finish_reason not in GOOD_FINISH:
        issues.append(f"finish_reason={call.finish_reason}")
    issues.extend(_message_issues(response, unparsed))
    return tuple(issues)


def segment_issues(chain: _Chain, final: Call, unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED) -> tuple[str, ...]:
    """Issues of the final response plus every earlier assistant turn kept in its history."""
    issues = list(response_issues(final, unparsed))
    unsupported = sorted({t for c in chain.calls for t in c.unsupported})
    if unsupported:
        issues.append(f"unsupported content blocks: {unsupported}")
    for message in final.messages:
        if message.get("role") == "assistant":
            issues.extend(f"history: {i}" for i in _message_issues(message, unparsed))
    truncated = {signature(c.response) for c in chain.calls if c is not final and c.finish_reason == "length"}
    truncated.discard(None)
    if any(m.get("role") == "assistant" and signature(m) in truncated for m in final.messages):
        issues.append("history: truncated")
    return tuple(dict.fromkeys(issues))


def _summary_of(call: Call) -> str:
    return _norm(text_of((call.response or {}).get("content")))[:200]


def _confirmed_standalone(chains: list[_Chain], index: int, markers: list[str]) -> bool:
    """A history-less, tool-less call is a compaction only if a later chain starts from its output.

    This keeps title/topic calls that quote a task mentioning "summarize ..." out of the data.
    """
    chain = chains[index]
    final = _final_call(chain)
    first = chain.calls[0]
    if first.kind == "sim" or final is None or len(chain.calls) != 1 or first.tools or _has_history(first):
        return False
    if not is_compaction_call(first, markers):
        return False
    summary = _summary_of(final)
    if len(summary) < MIN_SUMMARY_CHARS:
        return False
    return any(
        _contains_summary(later.calls[0], [summary]) for later in chains[index + 1 :] if later.calls[0].kind != "sim"
    )


def build_segments(logs: LogPaths, compaction_markers: list[str],
                   unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED) -> list[Segment]:
    chains = build_chains(load_calls(logs), compaction_markers)
    segments: list[Segment] = []
    summaries: list[str] = []
    seen_main = False
    for position, chain in enumerate(chains):
        final = _final_call(chain)
        if final is None:
            continue
        first, last = chain.calls[0], chain.calls[-1]
        if first.kind == "sim":
            segments.append(
                Segment(
                    index=len(segments), kind=USERSIM, compacted=False,
                    messages=(*final.messages, _clean_message(final.response or {})), tools=final.tools,
                    first_seq=first.seq, last_seq=last.seq, n_calls=len(chain.calls),
                )
            )
            continue
        standalone = _confirmed_standalone(chains, position, compaction_markers)
        ends_in_compaction = standalone or (_has_history(last) and is_compaction_call(last, compaction_markers))
        has_tools = any(c.tools for c in chain.calls)
        if standalone:
            kind = COMPACTION
        elif _contains_summary(first, summaries):
            kind = CONTINUATION
        elif has_tools and not seen_main:
            kind = MAIN
            seen_main = True
        elif has_tools:
            kind = SUBAGENT
        else:
            kind = AUX
        if ends_in_compaction:
            summary = _summary_of(final)
            if len(summary) >= MIN_SUMMARY_CHARS:
                summaries.append(summary)
        segments.append(
            Segment(
                index=len(segments),
                kind=kind,
                compacted=ends_in_compaction and kind != COMPACTION,
                messages=(*final.messages, _clean_message(final.response or {})),
                tools=final.tools,
                first_seq=first.seq,
                last_seq=chain.calls[-1].seq,
                n_calls=len(chain.calls),
                issues=segment_issues(chain, final, unparsed),
                model=final.model,
            )
        )
    return segments


def rollout_issues(segments: list[Segment]) -> list[str]:
    """Reasons a whole attempt must not be exported, beyond per-segment issues."""
    trainable = [s for s in segments if s.kind in TRAINABLE_KINDS]
    issues = sorted({f"segment {s.index}: {i}" for s in trainable for i in s.issues})
    main = next((s for s in trainable if s.kind == MAIN), None)
    if main is None:
        issues.append("no main segment")
    else:
        issues += [f"segment {s.index}: served by {s.model!r}, not by the main model {main.model!r}"
                   for s in trainable if s.model != main.model]
    if trainable:
        last = max(trainable, key=lambda s: s.last_seq)
        for s in trainable:
            if s.messages[-1].get("tool_calls") and (s is last or s.kind == SUBAGENT):
                issues.append(f"segment {s.index}: ended mid-action (last turn is an unanswered tool call)")
    return issues


def sim_replies(segments: list[Segment]) -> list[str]:
    """What the simulated user said (residues of its responses), in order."""
    out = []
    for segment in segments:
        if segment.kind == USERSIM:
            for message in segment.messages:
                if message.get("role") == "assistant" and (text := residue(text_of(message.get("content")))):
                    out.append(text)
    return list(dict.fromkeys(out))


def summarize(segments: list[Segment]) -> dict[str, int]:
    return {
        "n_segments": len(segments),
        "n_compactions": sum(s.kind == COMPACTION or s.compacted for s in segments),
        "n_subagents": sum(s.kind == SUBAGENT for s in segments),
        "n_aux": sum(s.kind == AUX for s in segments),
        "n_usersim": sum(s.kind == USERSIM for s in segments),
        "n_calls": sum(s.n_calls for s in segments),
    }


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n…[{len(text) - limit} chars truncated]"


# Context a harness adds to user turns (claude-code <system-reminder>, codex <environment_context> …)
_WRAPPED = re.compile(r"<([A-Za-z][\w-]*)\b[^>]*>.*?</\1>", re.S)


def residue(text: str) -> str:
    """A user turn without harness-added, tag-wrapped context, whitespace-normalised: what the
    user (instruction or simulated user) actually said."""
    return _norm(_WRAPPED.sub(" ", text))


def _render_message(message: dict[str, Any], limit: int, simulated: frozenset[str] = frozenset()) -> str:
    role = message.get("role", "?")
    if role == "system":
        return f"**system**: [omitted, {len(text_of(message.get('content')))} chars]"
    lines = []
    body = text_of(message.get("content"))
    from_sim = role == "user" and residue(body) in simulated
    label = "user (simulated user)" if from_sim else role
    if body:
        lines.append(f"**{label}**: {_clip(body, limit)}")
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        lines.append(f"**{role} → tool** `{fn.get('name')}`: {_clip(str(fn.get('arguments', '')), limit)}")
    return "\n\n".join(lines) or f"**{role}**: (empty)"


def render_transcript(segments: list[Segment], limit: int = 3000) -> str:
    """Chronological, human-readable view for the judge.

    Auxiliary calls and the simulated user's own calls are left out; user turns that came from
    the simulator are labelled as such.
    """
    simulated = frozenset(sim_replies(segments))
    out = ["# Rollout transcript", ""]
    for segment in segments:
        if segment.kind in (AUX, USERSIM):
            continue
        out.append(f"## Segment {segment.index} — {segment.kind}")
        if segment.kind == CONTINUATION:
            out.append("_(context was compacted; this segment starts from a summary)_")
        out.append("")
        for i, message in enumerate(segment.messages):
            is_last = i == len(segment.messages) - 1
            if segment.compacted and is_last:
                out.append("--- [compaction summary written by the agent] ---")
            out.append(_render_message(message, limit, simulated))
            out.append("")
    return "\n".join(out)


# --- executor ----------------------------------------------------------------------------------

GATEWAY_LOG, WORKSPACE, RESULT = "gateway.jsonl", "workspace", "result.json"
STATUSES = ("ok", "timeout", "error")


async def execute(config: Config, handoff_dir: Path, handoff_id: str, attempt_dir: Path, attempt: str,
                  model: str | None = None) -> dict[str, Any]:
    """Run the executor for one attempt; ``attempt_dir/out`` is its result dir. ``model``
    overrides config.model (e.g. harness.solve_model)."""
    out = attempt_dir / "out"
    if out.exists() and not remove_tree(out):
        raise OSError(f"cannot clear {out}")
    out.mkdir(parents=True)
    variables = {"python": sys.executable, **config.template_vars, "handoff": str(handoff_dir.resolve()),
                 "out": str(out.resolve()), "harness": config.executor.harness, "model": model or config.model or "",
                 "handoff_id": handoff_id, "attempt": attempt}
    invocation = render_template(CliTemplate(argv=config.executor.command, stdin=False), variables, None)
    started = time.time()
    result = await run_process(invocation, attempt_dir, config.executor.timeout_s,
                               attempt_dir / "exec.stdout.log", attempt_dir / "exec.stderr.log",
                               minimal_env(config.executor.env_passthrough))
    record = {"returncode": result.returncode, "timed_out": result.timed_out, "duration_s": result.duration_s,
              "started": started, "ended": time.time(), "harness": config.executor.harness, "attempt": attempt}
    write_json(attempt_dir / "exec.json", record)
    return record


# --- attempt status and turn checks ------------------------------------------------------------

OK, TIMEOUT, AGENT_ERROR, INFRA_ERROR = "ok", "timeout", "agent_error", "infra_error"


def _result(out: Path) -> tuple[dict[str, Any] | None, str]:
    try:
        data = read_json(out / RESULT)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, f"no valid {RESULT}: {type(exc).__name__}"
    if not isinstance(data, dict) or data.get("status") not in STATUSES:
        return None, f"{RESULT} has no valid status"
    return data, ""


def _status(out: Path, process: dict[str, Any] | None, stats: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """``infra_error`` (the run itself failed: re-run it), ``agent_error`` / ``timeout`` (a failed
    attempt) or ``ok``."""
    if process and process.get("timed_out"):
        return INFRA_ERROR, "the executor itself timed out", {}
    result, problem = _result(out)
    if result is None:
        return INFRA_ERROR, problem, {}
    if result["status"] == "error":
        if stats["last_failed"] and not stats["last_completed_infra_failed"]:
            # the harness stopped because the model rejected the agent's own request (e.g. a
            # prompt longer than the context): a failed attempt, not something to re-run
            return AGENT_ERROR, f"the agent's request was rejected: {stats['last_error']}"[:300], result
        return INFRA_ERROR, f"the executor reported an error: {result.get('error', '')}"[:300], result
    if stats["unsupported_protocols"]:
        return INFRA_ERROR, f"unsupported protocols {stats['unsupported_protocols']}", result
    if not stats["n_model_calls"]:
        return INFRA_ERROR, "the gateway log has no model call of the agent", result
    if stats["last_completed_infra_failed"]:
        return INFRA_ERROR, f"serving failure: {stats['last_error']}", result
    if result["status"] == "timeout":
        return TIMEOUT, "the agent ran out of time", result
    return OK, "", result


_SKILL_LAUNCHED = "Launching skill:"
_SKILL_BODY = "Base directory for this skill:"


def _user_messages(messages: list[dict[str, Any]]) -> list[str]:
    """Text of each user message, without the skill bodies the harness adds: when the agent
    calls the Skill tool, the result is "Launching skill: <name>" and the skill's body follows
    as user text. Only as many bodies as skills were launched are dropped."""
    out, launched = [], 0
    for message in messages:
        role, content = message.get("role"), message.get("content")
        if role == "tool":
            launched += text_of(content).startswith(_SKILL_LAUNCHED)
            continue
        if role != "user":
            launched = 0 if role == "assistant" else launched
            continue
        parts = content if isinstance(content, list) else [{"type": "text", "text": text_of(content)}]
        kept = []
        for part in parts:
            if launched and isinstance(part, dict) and str(part.get("text") or "").lstrip().startswith(_SKILL_BODY):
                launched -= 1
                continue
            kept.append(part)
        launched = 0
        out.append(text_of(kept))
    return out


def _user_turns(segment: Segment, markers: list[str]) -> list[str]:
    """Residues of the user turns of a segment that came from the user (not tool results,
    not harness context, not a compaction request or the summary a continuation starts from)."""
    out = []
    users = _user_messages(segment.messages)
    for i, text in enumerate(users):
        if segment.kind == CONTINUATION and i == 0:
            continue  # the summary carrier
        if segment.compacted and i == len(users) - 1 and any(m.lower() in text.lower() for m in markers):
            continue  # the compaction request
        if said := residue(text):
            out.append(said)
    return out


def turn_problems(spec: TaskSpec, instruction: str, segments: list[Segment], result: dict[str, Any],
                  markers: list[str]) -> tuple[list[str], int]:
    """(problems, number of turns) of the conversation against its sources."""
    main = next((s for s in segments if s.kind == MAIN), None)
    if main is None:
        return ["no main segment"], 0
    turns = _user_turns(main, markers)
    if not turns or turns[0] != residue(instruction):
        return ["the first user turn is not the task's instruction.md"], 0
    later = turns[1:] + [t for s in segments if s.kind == CONTINUATION for t in _user_turns(s, markers)]
    if spec.mode == "single":
        return ([f"a single-turn task got {len(later)} more user turn(s)"] if later else []), 1
    replies = sim_replies(segments)
    injected = [t for t in later if t not in replies]
    problems = [f"{len(injected)} user turn(s) did not come from the simulated user"] if injected else []
    n_turns = 1 + len({t for t in later if t in replies})
    if spec.max_turns is not None and n_turns > spec.max_turns:
        problems.append(f"{n_turns} turns, more than max_turns={spec.max_turns}")
    if not result.get("done"):
        problems.append("the simulated user did not end the dialogue")
    return problems, n_turns


def harness_leaks(segments: list[Segment], patterns: list[str]) -> list[str]:
    """Trainable segments showing harness internals (gateway routes, placeholder credentials):
    the agent looked at its own harness; such a conversation must not be trained on."""
    compiled = [re.compile(p) for p in patterns]
    out = []
    for segment in segments:
        if segment.kind not in TRAINABLE_KINDS:
            continue
        text = json.dumps(segment.messages[1:], ensure_ascii=False)  # the system prompt may name the harness
        hits = sorted({p.pattern for p in compiled if p.search(text)})
        if hits:
            out.append(f"segment {segment.index}: shows harness internals ({hits})")
    return out


def missing_mcp_tools(task_dir: Path, segments: list[Segment]) -> list[str]:
    """MCP servers of the task whose tools never reached the main conversation."""
    if not (task_dir / MCP_SERVERS).is_file():
        return []
    names = {str((t.get("function") or {}).get("name", "")) for s in segments if s.kind == MAIN for t in s.tools}
    return [f"the tools of MCP server {server!r} never reached the agent (the server did not load)"
            for server in mcp_servers(task_dir) if not any(server in name for name in names)]


def analyse(task_dir: Path, spec: TaskSpec, out: Path, export: ExportConfig,
            process: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[Segment]]:
    """(report, segments) of one attempt's result dir."""
    log = out / GATEWAY_LOG
    stats = call_stats(log)
    status, reason, result = _status(out, process, stats)
    segments = build_segments(log, export.compaction_markers, unparsed_pattern(export.unparsed_tool_call_patterns)) \
        if log.exists() else []
    issues: list[str] = []
    n_turns = 0
    if status == OK:
        issues += rollout_issues(segments)
        instruction = (task_dir / INSTRUCTION).read_text(encoding="utf-8-sig")
        problems, n_turns = turn_problems(spec, instruction, segments, result, export.compaction_markers)
        issues += problems
        if (bad := corrupt_lines(log)):
            issues.append(f"{bad} unreadable line(s) in {GATEWAY_LOG}")
        if stats["n_blocked"]:
            issues.append(f"{stats['n_blocked']} request(s) blocked by the gateway")
        issues += missing_mcp_tools(task_dir, segments)
        issues += harness_leaks(segments, export.harness_patterns)
    report = {
        "status": status,
        "reason": reason,
        "clean": status == OK and not issues,
        "issues": issues,
        "turns": n_turns,
        "result": result,
        "calls": stats,
        "segments": summarize(segments),
        "n_trainable": sum(s.kind in TRAINABLE_KINDS for s in segments),
    }
    return report, segments
