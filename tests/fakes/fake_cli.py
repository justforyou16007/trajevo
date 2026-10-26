"""Stand-in for claude/codex in tests and the dry run.

``teacher --role R``: writes the files role R must produce (prompt arrives on stdin).
``rollout``: behaves like a minimal agent harness talking to ``--base-url`` (the gateway):
it sends chat requests, executes write_file tool calls in the cwd, and simulates an
auxiliary title call and, for LONG tasks, an in-place compaction followed by a continuation.

Pass/fail policy: the strong model always passes; the student passes on EASY tasks, fails on
HARD tasks, and otherwise passes on even rollout indices. Env switches for failure-path tests:
FAKE_VALIDATOR_REJECT (validator rejects), FAKE_FORCE_FAIL (every rollout fails),
FAKE_HANG_AFTER_FIRST_CALL (rollout hangs until killed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from trajevo.gateway import assemble_openai_stream

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a file in the working directory",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    }
]


def _write(path: str, data: Any) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data, indent=2) if not isinstance(data, str) else data, encoding="utf-8")


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# --- teacher roles ---------------------------------------------------------


def feedback(_prompt: str) -> None:
    tasks = sorted(p.name for p in Path("input/diagnostic").glob("*")) if Path("input/diagnostic").exists() else []
    _write(
        "directions.json",
        {
            "directions": [
                {
                    "id": "fake-gap",
                    "category": "fake-category",
                    "description": f"practice derived from {len(tasks)} diagnostic tasks",
                    "priority": 3,
                    "target_tasks": 3,
                }
            ]
        },
    )


def designer(prompt: str) -> None:
    match = re.search(r"Design \*\*(\d+) different tasks", prompt)
    n = int(match.group(1)) if match else 1
    flavours = ["NORMAL", "HARD", "EASY", "LONG"]
    for k in range(1, n + 1):
        flavour = flavours[(k - 1) % len(flavours)]
        _write(
            f"rubric_{k}.json",
            {
                "title": f"{flavour} fake task {k}",
                "summary": "write result.txt",
                "items": [
                    {"id": "r1", "text": "result.txt contains done", "kind": "deterministic", "critical": True,
                     "weight": 2, "how_to_verify": "cat result.txt"},
                    {"id": "r2", "text": "agent explains what it did", "kind": "judgment", "weight": 1},
                ],
            },
        )


def env_builder(_prompt: str) -> None:
    title = _read_json("rubric.json")["title"]
    flavour = title.split()[0]
    _write("instruction.md", f"[{flavour}] Create result.txt with the word that means finished. ({title})")
    _write("workspace/README.md", "fake workspace\n")


def validator(_prompt: str) -> None:
    if os.environ.get("FAKE_VALIDATOR_REJECT"):
        _write("validation.json", {"ok": False, "reasons": ["rubric item r2 is not inferable"]})
        return
    _write("validation.json", {"ok": True, "reasons": ["fake validator"]})


def judge(_prompt: str) -> None:
    rubric = _read_json("rubric.json")
    result = Path("workspace/result.txt")
    ok = result.exists() and result.read_text(encoding="utf-8").strip() == "done"
    verdicts = [{"id": item["id"], "passed": ok, "evidence": f"result.txt ok={ok}"} for item in rubric["items"]]
    _write("grade.json", {"verdicts": verdicts})


ROLES = {"feedback": feedback, "designer": designer, "env_builder": env_builder, "validator": validator, "judge": judge}


# --- rollout harness -------------------------------------------------------


class Harness:
    def __init__(self, base_url: str, model: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.calls = 0

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
        stream = self.calls % 2 == 1  # alternate to exercise both gateway paths
        self.calls += 1
        body: dict[str, Any] = {"model": self.model, "messages": messages, "stream": stream}
        if tools:
            body["tools"] = tools
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer fake"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read().decode()
        if os.environ.get("FAKE_HANG_AFTER_FIRST_CALL"):
            time.sleep(3600)
        if stream:
            return assemble_openai_stream(raw)["message"]
        return json.loads(raw)["choices"][0]["message"]


def _execute(message: dict[str, Any]) -> list[dict[str, Any]]:
    results = []
    for call in message.get("tool_calls") or []:
        args = json.loads(call["function"]["arguments"])
        _write(args["path"], args["content"])
        results.append({"role": "tool", "tool_call_id": call["id"], "content": f"wrote {args['path']}"})
    return results


def _mode(model: str, instruction: str, rollout_id: str) -> str:
    if os.environ.get("FAKE_FORCE_FAIL"):
        return "fail"
    if "strong" in model or "[EASY]" in instruction:
        return "pass"
    if "[HARD]" in instruction:
        return "fail"
    # rollout keys look like "<rollout_id>-<hex nonce>", rollout ids end in "-<index>"
    match = re.search(r"-(\d+)-[0-9a-f]{8,}$", rollout_id) or re.search(r"(\d+)(?!.*\d)", rollout_id)
    index = int(match.group(1)) if match else 0
    return "pass" if index % 2 == 0 else "fail"


def _agent_loop(h: Harness, messages: list[dict[str, Any]], max_steps: int = 6) -> list[dict[str, Any]]:
    for _ in range(max_steps):
        reply = h.chat(messages, TOOLS)
        messages = [*messages, {k: v for k, v in reply.items() if v is not None}]
        if not reply.get("tool_calls"):
            return messages
        messages = [*messages, *_execute(reply)]
        if any("notes.txt" in m.get("content", "") for m in messages[-1:]):
            return messages  # LONG task: stop here so the harness can compact
    return messages


def rollout(prompt: str, base_url: str, model: str, rollout_id: str) -> None:
    h = Harness(base_url, model)
    system = {"role": "system", "content": f"You are a fake harness. MODE: {_mode(model, prompt, rollout_id)}"}
    h.chat([{"role": "user", "content": f"Generate a title for: {prompt[:60]}"}], None)  # auxiliary call
    messages = _agent_loop(h, [system, {"role": "user", "content": prompt}])
    if "[LONG]" in prompt:
        compact = [*messages, {"role": "user", "content": "Please summarize the conversation so far."}]
        summary = h.chat(compact, TOOLS)["content"]
        continuation = [system, {"role": "user", "content": f"{prompt}\n\nSummary of previous work: {summary}"}]
        _agent_loop(h, continuation)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="mode", required=True)
    teacher = sub.add_parser("teacher")
    teacher.add_argument("--role", required=True)
    agent = sub.add_parser("rollout")
    agent.add_argument("--base-url", required=True)
    agent.add_argument("--model", required=True)
    agent.add_argument("--rollout-id", required=True)
    args = parser.parse_args()
    prompt = sys.stdin.read()
    if args.mode == "teacher":
        ROLES[args.role](prompt)
    else:
        rollout(prompt, args.base_url, args.model, args.rollout_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
