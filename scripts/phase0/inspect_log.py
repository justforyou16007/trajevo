"""Phase 0 helper: print what each logged call looks like, to calibrate compaction markers,
aux-call filtering and the training window for a real harness.

    python scripts/phase0/inspect_log.py logs/<rollout_id>.jsonl
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _text(content: object) -> str:
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return str(content or "")


def _new_user_text(messages: list[dict]) -> str:
    tail = []
    for m in reversed(messages):
        if m.get("role") in ("assistant", "tool"):
            break
        if m.get("role") == "user":
            tail.append(_text(m.get("content")))
    return " ".join(reversed(tail))


def main(path: str) -> None:
    max_prompt = 0
    history_reasoning = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        request = entry.get("request") or {}
        messages = request.get("messages") or []
        roles = "".join((m.get("role") or "?")[0] for m in messages)
        response = entry.get("response") or {}
        message = response.get("message") or {}
        reply = "tool_calls" if message.get("tool_calls") else _text(message.get("content"))[:60]
        usage = response.get("usage") or {}
        max_prompt = max(max_prompt, usage.get("prompt_tokens") or 0)
        assistants = [m for m in messages if m.get("role") == "assistant"]
        if assistants:
            history_reasoning.append(sum(bool(m.get("reasoning_content")) for m in assistants) / len(assistants))
        flags = []
        if entry.get("status") not in (None, 200) or entry.get("error"):
            flags.append(f"FAILED({entry.get('status')}: {entry.get('error')})")
        if response.get("error"):
            flags.append("STREAM_ERROR")
        if response.get("finish_reason") not in (None, "stop", "tool_calls"):
            flags.append(f"finish={response.get('finish_reason')}")
        print(
            f"seq={entry['seq']:<3} proto={entry['protocol']:<16} stream={entry['stream']!s:<5} "
            f"tools={len(request.get('tools') or [])!s:<3} msgs={len(messages):<3} roles={roles[-24:]:<24} "
            f"prompt_tokens={usage.get('prompt_tokens')!s:<6} new_user={_new_user_text(messages)[:70]!r} "
            f"-> {reply!r} {' '.join(flags)}"
        )
        if entry["protocol"] != "openai_chat":
            print("    (non-chat protocol: v1 cannot extract trajectories from this; see README Phase 0)")
    print(f"max prompt_tokens: {max_prompt}")
    if history_reasoning:
        share = sum(history_reasoning) / len(history_reasoning)
        print(f"share of past assistant turns that still carry reasoning_content: {share:.0%}")
        if share < 0.5:
            print("    -> the harness drops reasoning from history: only each segment's last turn has it "
                  "(decide whether to train with or without reasoning; see README Phase 0)")


if __name__ == "__main__":
    main(sys.argv[1])
