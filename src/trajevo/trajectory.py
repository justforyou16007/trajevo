"""Turn a rollout's gateway log into training segments and a judge transcript.

Calls are grouped into chains: a call joins the chain whose latest assistant response it
contains (or whose previous request it extends). This works for any harness and handles
compaction (history replaced by a summary), sub-agents (parallel chains) and auxiliary calls.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trajevo.storage import iter_jsonl

MAIN, CONTINUATION, COMPACTION, SUBAGENT, AUX = "main", "continuation", "compaction", "subagent", "aux"
TRAINABLE_KINDS = frozenset({MAIN, CONTINUATION, COMPACTION, SUBAGENT})
GOOD_FINISH = frozenset({None, "stop", "tool_calls"})
MIN_SUMMARY_CHARS = 20  # shorter "summaries" are too generic to identify a continuation

_WS = re.compile(r"\s+")
# Raw tool-call text that the server's parser failed to turn into ``tool_calls``.
_UNPARSED_TOOL_CALL = re.compile(r"^\s*(<tool_call>|<\|tool_call|\{\s*\"name\"\s*:\s*\"[^\"]+\"\s*,\s*\"arguments\")")
_INFRA_STATUSES = frozenset({None, 408, 429}) | frozenset(range(500, 600))


@dataclass(frozen=True)
class Call:
    seq: int
    messages: tuple[dict[str, Any], ...]
    tools: tuple[dict[str, Any], ...]
    response: dict[str, Any] | None  # None when the call failed (upstream error, bad status)
    finish_reason: str | None = None
    streamed: bool = False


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


def load_calls(log_path: Path) -> list[Call]:
    calls = []
    for entry in iter_jsonl(log_path):
        if entry.get("protocol") != "openai_chat":
            continue
        request = entry.get("request") or {}
        messages = request.get("messages")
        if not isinstance(messages, list):
            continue
        ok = _entry_ok(entry)
        response = entry.get("response") or {}
        calls.append(
            Call(
                seq=int(entry.get("seq", len(calls))),
                messages=tuple(messages),
                tools=tuple(request.get("tools") or ()),
                response=response.get("message") if ok else None,
                finish_reason=response.get("finish_reason") if ok else None,
                streamed=bool(entry.get("stream")),
            )
        )
    return sorted(calls, key=lambda c: c.seq)


def _infra_failure(entry: dict[str, Any]) -> bool:
    """A failed call caused by the serving side (5xx, connection, stream error), not by the request."""
    if _entry_ok(entry):
        return False
    if entry.get("error") or (entry.get("response") or {}).get("error"):
        return True
    status = entry.get("status")
    return status in _INFRA_STATUSES or status == 200  # 200 without a message: broken response


def call_stats(log_path: Path) -> dict[str, Any]:
    """Counts over every logged call (any protocol), used to tell infra failures from agent ones.

    4xx responses (e.g. a prompt longer than --max-model-len) are request problems: they are
    failed calls of the agent, not infrastructure failures.
    """
    entries = list(iter_jsonl(log_path))
    chat = [e for e in entries if e.get("protocol") == "openai_chat"]
    failed = [e for e in entries if not _entry_ok(e)]
    return {
        "n_logged": len(entries),
        "n_chat": len(chat),
        "n_ok": sum(_entry_ok(e) for e in chat),
        "n_failed": len(failed),
        "n_infra_failed": sum(_infra_failure(e) for e in entries),
        "other_protocols": sorted({str(e.get("protocol")) for e in entries} - {"openai_chat"}),
        "last_failed": bool(entries) and not _entry_ok(entries[-1]),
        "last_infra_failed": bool(entries) and _infra_failure(entries[-1]),
        "last_error": next((e.get("error") or e.get("status") for e in reversed(failed)), None),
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


def build_chains(calls: list[Call], markers: list[str]) -> list[_Chain]:
    chains: list[_Chain] = []
    for call in calls:
        scored = [(_link_score(chain, call, markers), chain.calls[-1].seq, chain) for chain in chains]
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


def _message_issues(message: dict[str, Any]) -> list[str]:
    issues = []
    content = text_of(message.get("content"))
    if not message.get("tool_calls") and _UNPARSED_TOOL_CALL.search(content):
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


def response_issues(call: Call) -> tuple[str, ...]:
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
    issues.extend(_message_issues(response))
    return tuple(issues)


def segment_issues(chain: _Chain, final: Call) -> tuple[str, ...]:
    """Issues of the final response plus every earlier assistant turn kept in its history."""
    issues = list(response_issues(final))
    for message in final.messages:
        if message.get("role") == "assistant":
            issues.extend(f"history: {i}" for i in _message_issues(message))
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
    if final is None or len(chain.calls) != 1 or first.tools or _has_history(first):
        return False
    if not is_compaction_call(first, markers):
        return False
    summary = _summary_of(final)
    if len(summary) < MIN_SUMMARY_CHARS:
        return False
    return any(_contains_summary(later.calls[0], [summary]) for later in chains[index + 1 :])


def build_segments(log_path: Path, compaction_markers: list[str]) -> list[Segment]:
    chains = build_chains(load_calls(log_path), compaction_markers)
    segments: list[Segment] = []
    summaries: list[str] = []
    seen_main = False
    for position, chain in enumerate(chains):
        final = _final_call(chain)
        if final is None:
            continue
        first, last = chain.calls[0], chain.calls[-1]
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
                issues=segment_issues(chain, final),
            )
        )
    return segments


def rollout_issues(segments: list[Segment]) -> list[str]:
    """Reasons a whole rollout must not be exported, beyond per-segment issues."""
    trainable = [s for s in segments if s.kind in TRAINABLE_KINDS]
    issues = sorted({f"segment {s.index}: {i}" for s in trainable for i in s.issues})
    if not any(s.kind == MAIN for s in trainable):
        issues.append("no main segment")
    if trainable:
        last = max(trainable, key=lambda s: s.last_seq)
        for s in trainable:
            if s.messages[-1].get("tool_calls") and (s is last or s.kind == SUBAGENT):
                issues.append(f"segment {s.index}: ended mid-action (last turn is an unanswered tool call)")
    return issues


def summarize(segments: list[Segment]) -> dict[str, int]:
    return {
        "n_segments": len(segments),
        "n_compactions": sum(s.kind == COMPACTION or s.compacted for s in segments),
        "n_subagents": sum(s.kind == SUBAGENT for s in segments),
        "n_aux": sum(s.kind == AUX for s in segments),
        "n_calls": sum(s.n_calls for s in segments),
    }


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}\n…[{len(text) - limit} chars truncated]"


def _render_message(message: dict[str, Any], limit: int) -> str:
    role = message.get("role", "?")
    if role == "system":
        return f"**system**: [omitted, {len(text_of(message.get('content')))} chars]"
    lines = []
    body = text_of(message.get("content"))
    if body:
        lines.append(f"**{role}**: {_clip(body, limit)}")
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        lines.append(f"**{role} → tool** `{fn.get('name')}`: {_clip(str(fn.get('arguments', '')), limit)}")
    return "\n\n".join(lines) or f"**{role}**: (empty)"


def render_transcript(segments: list[Segment], limit: int = 3000) -> str:
    """Chronological, human-readable view for the judge; auxiliary calls are left out."""
    out = ["# Rollout transcript", ""]
    for segment in segments:
        if segment.kind == AUX:
            continue
        out.append(f"## Segment {segment.index} — {segment.kind}")
        if segment.kind == CONTINUATION:
            out.append("_(context was compacted; this segment starts from a summary)_")
        out.append("")
        for i, message in enumerate(segment.messages):
            is_last = i == len(segment.messages) - 1
            if segment.compacted and is_last:
                out.append("--- [compaction summary written by the agent] ---")
            out.append(_render_message(message, limit))
            out.append("")
    return "\n".join(out)
