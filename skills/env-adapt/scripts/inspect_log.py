"""env-adapt helper: print what each logged call looks like (both protocols).

    python skills/env-adapt/scripts/inspect_log.py probe_logs/<key>.jsonl

Shows per call: protocol, stream, tool count, message roles, prompt tokens, the newest user /
system text (to find compaction prompts) and the reply. Also reports empty-content replies
with output tokens (the known proxy edge case) and whether history keeps reasoning.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from trajevo.anthropic import normalize_assistant, normalize_request


def _text(content: object) -> str:
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return str(content or "")


def _new_request_text(messages: list[dict]) -> str:
    tail = []
    for m in reversed(messages):
        if m.get("role") in ("assistant", "tool"):
            break
        tail.append(_text(m.get("content")))
    return " ".join(reversed(tail))


def main(path: str) -> None:
    max_prompt, empty_with_output, history_reasoning = 0, 0, []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        request, response = entry.get("request") or {}, entry.get("response") or {}
        if entry.get("protocol") == "anthropic":
            messages, tools = normalize_request(request)
            raw = response.get("message")
            message = normalize_assistant(raw.get("content")) if isinstance(raw, dict) else {}
            usage = response.get("usage") or {}
            prompt_tokens, output_tokens = usage.get("input_tokens"), usage.get("output_tokens")
            if isinstance(raw, dict) and not raw.get("content") and (output_tokens or 0) > 0:
                empty_with_output += 1
        else:
            messages, tools = request.get("messages") or [], request.get("tools") or []
            message = response.get("message") or {}
            usage = response.get("usage") or {}
            prompt_tokens = usage.get("prompt_tokens")
        max_prompt = max(max_prompt, prompt_tokens or 0)
        assistants = [m for m in messages if m.get("role") == "assistant"]
        if assistants:
            history_reasoning.append(sum(bool(m.get("reasoning_content")) for m in assistants) / len(assistants))
        roles = "".join((m.get("role") or "?")[0] for m in messages)
        reply = "tool_calls" if message.get("tool_calls") else _text(message.get("content"))[:60]
        flags = []
        if entry.get("status") not in (None, 200) or entry.get("error"):
            flags.append(f"FAILED({entry.get('status')}: {entry.get('error')})")
        print(f"seq={entry.get('seq'):<3} kind={entry.get('kind', '?'):<8} proto={entry.get('protocol'):<12} "
              f"stream={entry.get('stream')!s:<5} tools={len(tools):<3} msgs={len(messages):<3} roles={roles[-20:]:<20} "
              f"prompt_tokens={prompt_tokens!s:<7} new={_new_request_text(messages)[:70]!r} -> {reply!r} {' '.join(flags)}")
    print(f"max prompt tokens: {max_prompt}")
    print(f"empty replies with output tokens: {empty_with_output}")
    if history_reasoning:
        print(f"share of past assistant turns that keep reasoning: {sum(history_reasoning) / len(history_reasoning):.0%}")


if __name__ == "__main__":
    main(sys.argv[1])
