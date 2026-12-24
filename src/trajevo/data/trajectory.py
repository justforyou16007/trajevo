"""Reconstruct trainable contexts from recorded model requests; no harness execution."""
from __future__ import annotations
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from trajevo.core.config import DEFAULT_UNPARSED_TOOL_CALL_PATTERNS
from trajevo.data.records import normalize_assistant, normalize_finish, normalize_request, normalize_responses_request

# --- reconstruction ----------------------------------------------------------------------------

MAIN, CONTINUATION, COMPACTION, SUBAGENT, AUX = "main", "continuation", "compaction", "subagent", "aux"
USERSIM = "usersim"  # calls of the simulated user (gateway kind "sim"): never trained on
TRAINABLE_KINDS = frozenset({MAIN, CONTINUATION, COMPACTION, SUBAGENT})
MODEL_PROTOCOLS = frozenset({"openai_chat", "anthropic", "openai_responses"})
GOOD_FINISH = frozenset({None, "stop", "tool_calls"})
MIN_SUMMARY_CHARS = 20  # shorter "summaries" are too generic to identify a continuation

_WS = re.compile(r"\s+")
# Raw tool-call text that the server's parser failed to turn into ``tool_calls``
# (model-family specific patterns).
DEFAULT_UNPARSED = re.compile("|".join(f"(?:{p})" for p in DEFAULT_UNPARSED_TOOL_CALL_PATTERNS))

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
    parent_tool_use_id: str | None = None
    ts: float | None = None
    latency_s: float | None = None
    status: int | None = None
    unsupported: tuple[str, ...] = ()  # content block types the internal shape cannot represent


@dataclass
class _Chain:
    spawned: bool = False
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
    call_seqs: tuple[int, ...] = ()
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


class Loaded(list):
    """A recording read once: its entries merged in time order, and how many lines were unreadable.
    Every function here that takes log paths takes one too, so a caller that checks a recording
    several ways reads it once."""
    bad = 0


LogPaths = Path | list[Path] | tuple[Path, ...] | Loaded


def _paths(logs: LogPaths) -> list[Path]:
    return [logs] if isinstance(logs, Path) else list(logs)


def _read_log(path: Path) -> tuple[list[dict[str, Any]], int]:
    """(entries, number of unreadable lines) — a gateway killed mid-append leaves a partial line.
    Requests the gateway stored as differences come back whole (`compact.expand`)."""
    from trajevo.data.compact import expand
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
    expand(entries)
    return entries, bad


def corrupt_lines(logs: LogPaths) -> int:
    return load(logs).bad


def load(logs: LogPaths) -> Loaded:
    """Read gateway logs once (see `Loaded`); a `Loaded` comes back as it is."""
    if isinstance(logs, Loaded):
        return logs
    merged, bad = [], 0
    for index, path in enumerate(_paths(logs)):
        found, unreadable = _read_log(path)
        bad += unreadable
        for entry in found:
            merged.append((float(entry.get("ts") or 0), index, int(entry.get("seq") or 0), entry))
    merged.sort(key=lambda item: item[:3])
    entries = [entry for *_, entry in merged]
    responses = {}
    for entry in entries:
        if entry.get("protocol") != "openai_responses":
            continue
        request = entry.get("request") or {}
        items = request.get("input") or []
        if isinstance(items, str):
            items = [{"role": "user", "content": items}]
        previous = request.get("previous_response_id")
        if previous:
            if previous not in responses:
                entry["missing_response_history"] = True
            else:
                items = responses[previous] + items
                entry["request"] = {**request, "input": items}
        response = entry.get("response") or {}
        if response.get("response_id") and not entry.get("missing_response_history"):
            responses[response["response_id"]] = items + response.get("output", [])
    loaded = Loaded(entries)
    loaded.bad = bad
    return loaded


def load_entries(logs: LogPaths) -> list[dict[str, Any]]:
    """Entries of several gateway logs merged in time order (e.g. solver log + local sim log)."""
    return load(logs)


def _normalize(entry: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any] | None, str | None] | None:
    """(messages, tools, response message, finish reason) in the internal shape, or None."""
    request = entry.get("request") or {}
    response = entry.get("response") or {}
    if entry.get("protocol") == "openai_responses":
        if entry.get("missing_response_history"):
            return None
        messages, tools = normalize_responses_request(request)
        return messages, tools, response.get("message"), response.get("finish_reason")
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
    if entry.get("protocol") == "openai_responses":
        request, response = entry.get("request") or {}, entry.get("response") or {}
        items = request.get("input") or []
        items = items if isinstance(items, list) else []
        items = items + response.get("output", [])
        known = {"message", "function_call", "function_call_output", "reasoning"}
        found = {str(item.get("type")) for item in items if item.get("type", "message") not in known}
        if any(item.get("encrypted_content") for item in items):
            found.add("encrypted reasoning context")
        return tuple(sorted(found))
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
                parent_tool_use_id=entry.get("parent_tool_use_id") or (entry.get("request") or {}).get("parent_tool_use_id"),
                ts=entry.get("ts"), latency_s=entry.get("latency_s"), status=entry.get("status"),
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
        "unsupported_protocols": sorted({str(e.get("protocol")) for e in entries} - MODEL_PROTOCOLS - {"other", "probe", "blocked"}),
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


def agent_spawns(call: Call) -> list[dict]:
    return [tc for tc in (call.response or {}).get("tool_calls") or []
            if (tc.get("function") or {}).get("name", "").lower() in {"task", "agent", "spawn_agent"}]


def spawn_prompt(tc: dict) -> str:
    args = tc["function"].get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return ""
    if isinstance(args, dict):
        return str(args.get("prompt") or args.get("message") or args.get("p") or "").strip()
    return ""


def build_chains(calls: list[Call], markers: list[str]) -> list[_Chain]:
    chains: list[_Chain] = []
    pending = []
    summaries = []
    for call in calls:
        # A fork can inherit the parent's full history. A fresh task instruction
        # takes precedence over that shared prefix, even for tool-less children.
        spawned = False
        if pending and call.kind != "sim":
            tail = text_of(call.messages[-1].get("content")).lower() if call.messages and call.messages[-1].get("role") == "user" else ""
            for tc in pending:
                prompt = spawn_prompt(tc)
                if (call.parent_tool_use_id and call.parent_tool_use_id == tc.get("id")) or (prompt and prompt.lower() == tail.strip()):
                    pending.remove(tc)
                    spawned = True
                    break
        pending.extend(agent_spawns(call))
        # Standalone summaries may preserve an old assistant message as well.
        continuation = next((text for text in summaries if call.kind != "sim" and _contains_summary(call, [text])), None)
        if continuation:
            summaries.remove(continuation)
        if call.kind != "sim" and is_compaction_call(call, markers):
            summary = _summary_of(call)
            if len(summary) >= MIN_SUMMARY_CHARS:
                summaries.append(summary)
        candidates = [] if spawned or continuation else [c for c in chains if _group(c.calls[0].kind) == _group(call.kind)]
        scored = [(_link_score(chain, call, markers), chain.calls[-1].seq, chain) for chain in candidates]
        best = max((s for s in scored if s[0] > 0), key=lambda s: (s[0], s[1]), default=None)
        if best is None:
            target = _Chain(spawned=spawned)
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
    text = text_of((call.response or {}).get("content"))
    # Some clients discard the analysis and the wrapper before reinjection.
    summary = re.search(r"<summary>(.*?)</summary>", text, re.S | re.I)
    return _norm(summary.group(1) if summary else text)[:200]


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
                   unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED, one_conversation: bool = False) -> list[Segment]:
    """The recording's segments. With `one_conversation` (a harness trial: one agent conversation,
    no compaction or subagents), only the last conversation is the trial; earlier ones were runs of it
    abandoned when a service failed."""
    return segments_from_calls(load_calls(logs), compaction_markers, unparsed, one_conversation)


def segments_from_calls(calls: list[Call], compaction_markers: list[str],
                        unparsed: re.Pattern[str] | None = DEFAULT_UNPARSED, one_conversation: bool = False) -> list[Segment]:
    chains = build_chains(calls, compaction_markers)
    if one_conversation and any(is_compaction_call(c, compaction_markers) or agent_spawns(c) for c in calls):
        one_conversation = False
    agent_chains = [index for index, chain in enumerate(chains) if chain.calls[0].kind != "sim" and _final_call(chain)]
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
        # A conversation that ended in failed calls and was followed by another was abandoned (a trial
        # bought again after a model outage, recorded in the same log): what follows is the trial.
        later = [index for index in agent_chains if index > position]
        abandoned = bool(later) and (last.response is None or one_conversation)
        if abandoned:
            kind = AUX
        elif standalone:
            kind = COMPACTION
        elif chain.spawned:
            kind = SUBAGENT
        elif _contains_summary(first, summaries):
            kind = CONTINUATION
            summaries.remove(next(text for text in summaries if _contains_summary(first, [text])))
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
                call_seqs=tuple(c.seq for c in chain.calls),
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


def _argument_text(arguments: Any) -> str:
    return arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)


def sizes(messages: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, int]:
    """How a conversation's text divides: the assistant's reasoning, its replies and its tool
    arguments (what a model learns to write), and the tool results (what it reads), in characters."""
    assistants = [m for m in messages if m.get("role") == "assistant"]
    calls = [tc for m in assistants for tc in m.get("tool_calls") or []]
    return {"assistant_turns": len(assistants), "tool_calls": len(calls),
            "reasoning_chars": sum(len(m.get("reasoning_content") or "") for m in assistants),
            "content_chars": sum(len(text_of(m.get("content"))) for m in assistants),
            "tool_argument_chars": sum(len(_argument_text((tc.get("function") or {}).get("arguments", ""))) for tc in calls),
            "tool_result_chars": sum(len(text_of(m.get("content"))) for m in messages if m.get("role") == "tool")}


def usage_tokens(logs: LogPaths) -> dict[str, int] | None:
    """The tokens of a try as its model's service counted them, from the recorded responses: the
    largest context a call reached (`context`, prompt and completion), and what the model wrote
    (`output`) and of it reasoned (`reasoning`, when the service says). None when no response
    carries usage."""
    context = output = reasoning = 0
    found = False
    for entry in load(logs):
        usage = (entry.get("response") or {}).get("usage") if isinstance(entry.get("response"), dict) else None
        if entry.get("kind") != "agent" or not isinstance(usage, dict):
            continue
        found = True
        if entry.get("protocol") == "anthropic":
            if not entry.get("usage_normalized"):
                from trajevo.data.records import non_thinking_chars, normalize_anthropic_usage
                usage, _ = normalize_anthropic_usage(usage, request_chars=non_thinking_chars(entry.get("request")))
            prompt = sum(usage.get(name) or 0 for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            completion, thought = usage.get("output_tokens") or 0, 0
        else:  # OpenAI chat or responses
            prompt = usage.get("prompt_tokens", usage.get("input_tokens")) or 0
            completion = usage.get("completion_tokens", usage.get("output_tokens")) or 0
            details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
            thought = details.get("reasoning_tokens") or 0
        context, output, reasoning = max(context, prompt + completion), output + completion, reasoning + thought
    return {"context": context, "output": output, "reasoning": reasoning} if found else None


def failed_call_ids(logs: LogPaths) -> set[str]:
    """Tool calls a recording shows to have failed: Anthropic tool results marked `is_error` (other
    protocols do not say)."""
    failed = set()
    for entry in load(logs):
        if entry.get("protocol") != "anthropic":
            continue
        for message in (entry.get("request") or {}).get("messages") or []:
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("is_error"):
                    failed.add(str(block.get("tool_use_id")))
    return failed


def failed_turns(messages: list[dict[str, Any]] | tuple[dict[str, Any], ...], failed: set[str]) -> list[int]:
    """Positions of the assistant messages holding a failed tool call, for a trainer that leaves
    them out of the loss."""
    return [index for index, message in enumerate(messages) if message.get("role") == "assistant"
            and any(str(tc.get("id")) in failed for tc in message.get("tool_calls") or [])]


def sim_replies(segments: list[Segment]) -> list[str]:
    """What the simulated user said (residues of its responses), in order."""
    out = []
    for segment in segments:
        if segment.kind == USERSIM:
            for message in segment.messages:
                if message.get("role") == "assistant" and (text := residue(text_of(message.get("content")))):
                    out.append(text)
    return list(dict.fromkeys(out))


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
    """Chronological, human-readable view of a solver rollout for its task author.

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
