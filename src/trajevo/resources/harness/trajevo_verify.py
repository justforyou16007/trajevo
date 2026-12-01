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

OUT = Path(os.environ.get("TRAJEVO_OUT", "/trial/out"))
INITIAL = Path(os.environ.get("TRAJEVO_INITIAL", str(OUT / ".initial")))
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


def initial(name: str):
    """The initial exported baseline of `name` right after seeding (before any agent action)."""
    path = INITIAL / name
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else text


def unchanged(name: str) -> bool:
    """Whether the exported file `name` is identical to its initial seeded baseline."""
    return state(name) == initial(name)


def unchanged_except(name: str, allowed_keys=(), *, section: str | None = None, id_field: str = "id") -> tuple[bool, list[str]]:
    """Verify that every record in JSON file `name` (or `data[section]`) outside `allowed_keys`
    stayed identical to its initial seeded baseline. Works for both dict-keyed tables and lists of
    record dicts (keyed by `id_field`). Returns ``(ok, changed_or_extra_ids)``."""
    allowed = {str(k) for k in allowed_keys}
    before, after = initial(name), state(name)
    if section is not None:
        if not isinstance(before, dict) or not isinstance(after, dict):
            return False, [f"{name} is not a JSON object"]
        before, after = before.get(section), after.get(section)
    if isinstance(before, dict) and isinstance(after, dict):
        diffs = [str(k) for k in set(before) | set(after)
                 if str(k) not in allowed and before.get(k) != after.get(k)]
        return not diffs, sorted(diffs)
    if isinstance(before, list) and isinstance(after, list) and all(isinstance(x, dict) and id_field in x for x in before + after):
        bmap = {str(x[id_field]): x for x in before}
        amap = {str(x[id_field]): x for x in after}
        diffs = [k for k in set(bmap) | set(amap) if k not in allowed and bmap.get(k) != amap.get(k)]
        return not diffs, sorted(diffs)
    ok = before == after
    return ok, ([] if ok else [section or name])


JUDGE_TRIES = 2  # a judge reply without a usable verdict is asked again once before the verifier raises


def judge(question: str, criteria: str, text: str | None = None) -> tuple[bool, str]:
    """Ask the judge model whether a text meets the criteria: the agent's final answer, or `text`
    (everything it said, `replies()`, or what it wrote into the state: an email's body, a note). A
    reply without a usable verdict is asked again once; then, as on any other error, it raises."""
    from model import Model  # the harness's model client, on the verifier's path
    prompt = (f"Decide whether an agent's answer meets the criteria. Reply with JSON only: "
              f'{{"pass": true or false, "reason": "<one sentence>"}}.\n\nQuestion:\n{question}\n\n'
              f"Criteria:\n{criteria}\n\nAnswer:\n{answer() if text is None else text}")
    client = Model({"protocol": "anthropic", "base_url": os.environ["JUDGE_BASE_URL"], "model": os.environ["JUDGE_MODEL"],
                    "key": os.environ["JUDGE_API_KEY"], "max_output_tokens": 16000})
    for attempt in range(JUDGE_TRIES):
        reply = client.complete("", [client.user(prompt)], []).text
        try:
            verdict = json.loads(reply[reply.index("{"):reply.rindex("}") + 1])
            if not isinstance(verdict, dict) or not isinstance(verdict.get("pass"), bool):
                raise ValueError(f"the judge gave no true or false verdict: {reply[:200]}")
            return verdict["pass"], str(verdict.get("reason", ""))
        except ValueError:
            if attempt == JUDGE_TRIES - 1:
                raise
    raise AssertionError("unreachable")


def finish(passed: bool, reason: str, partial: float | None = None, **details) -> None:
    VERDICT.mkdir(parents=True, exist_ok=True)
    reward: dict[str, float] = {"task_completed_correctly": int(bool(passed))}
    if partial is not None:
        reward["partial_credit"] = max(0.0, min(1.0, float(partial)))
    (VERDICT / "reward.json").write_text(json.dumps(reward), encoding="utf-8")
    (VERDICT / "details.json").write_text(json.dumps({"reason": reason, **details}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(("PASS: " if passed else "FAIL: ") + reason, file=sys.stderr)
