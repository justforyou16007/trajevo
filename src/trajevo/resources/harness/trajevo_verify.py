"""Helpers for a harness task's tests/verify.py. The verifier runs apart from the agent, with the
trial's output mounted read-only at /trial/out, the task's tests at /tests and the environment's
provided files at /env/provided.

    from trajevo_verify import actions, answer, finish, judge, mentions_amount, replies, state
    ok = state("ledger.json")["entries"]["EX-1"]["status"] == "CLEARED"
    finish(ok, "EX-1 cleared" if ok else "EX-1 is still open")

`finish` writes /verdict/reward.json (task_completed_correctly 0 or 1, optional partial_credit)
and /verdict/details.json. A missing or wrong output is a 0. A broken verifier or judge raises,
and the trial is then unscored instead of failed.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import sys
import urllib.request

OUT = Path(os.environ.get("TRAJEVO_OUT", "/trial/out"))
VERDICT = Path(os.environ.get("TRAJEVO_VERDICT", "/verdict"))


def result() -> dict:
    return json.loads((OUT / "result.json").read_text(encoding="utf-8"))


def answer() -> str:
    """The agent's final reply: in a conversation, its last message to the user, often a goodbye."""
    return result().get("final_answer") or ""


def replies() -> str:
    """Everything the agent said to the user, in order: what a conversation told the customer."""
    return "\n\n".join(result().get("replies") or [answer()])


def mentions_amount(text: str, amount: float) -> bool:
    """Whether the text states this amount in any usual way: 17000, 17,000, $17,000.00, 17k."""
    for match in re.finditer(r"(?<![\w.])\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s?([kK])?(?![\w])", text):
        value = float(match.group(1).replace(",", "") + ("." + match.group(2) if match.group(2) else ""))
        if match.group(3):
            value *= 1000
        if abs(value - amount) < 0.005:
            return True
    return False


def actions(side: str | None = "agent") -> list[dict]:
    """Tool calls in order, as {"side", "tool", "arguments", "error"}."""
    return [a for a in result().get("actions", []) if side is None or a["side"] == side]


def state(name: str):
    """A file the environment exported, parsed when it is JSON."""
    path = OUT / name
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text


def judge(question: str, criteria: str) -> tuple[bool, str]:
    """Ask the judge model whether the agent's final answer meets the criteria. Errors raise."""
    prompt = (f"Decide whether an agent's answer meets the criteria. Reply with JSON only: "
              f'{{"pass": true or false, "reason": "<one sentence>"}}.\n\nQuestion:\n{question}\n\n'
              f"Criteria:\n{criteria}\n\nAnswer:\n{answer()}")
    body = {"model": os.environ["JUDGE_MODEL"], "max_tokens": 16000, "messages": [{"role": "user", "content": prompt}]}
    request = urllib.request.Request(os.environ["JUDGE_BASE_URL"].rstrip("/") + "/v1/messages",
                                     data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json", "x-api-key": os.environ["JUDGE_API_KEY"],
                                              "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(request, timeout=600) as response:
        data = json.loads(response.read().decode("utf-8"))
    text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
    verdict = json.loads(text[text.index("{"):text.rindex("}") + 1])
    return bool(verdict["pass"]), str(verdict.get("reason", ""))


def finish(passed: bool, reason: str, partial: float | None = None, **details) -> None:
    VERDICT.mkdir(parents=True, exist_ok=True)
    reward: dict[str, float] = {"task_completed_correctly": int(bool(passed))}
    if partial is not None:
        reward["partial_credit"] = max(0.0, min(1.0, float(partial)))
    (VERDICT / "reward.json").write_text(json.dumps(reward), encoding="utf-8")
    (VERDICT / "details.json").write_text(json.dumps({"reason": reason, **details}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(("PASS: " if passed else "FAIL: ") + reason, file=sys.stderr)
