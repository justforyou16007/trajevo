"""`trajevo_verify`, the helpers a harness task's verifier imports."""
import json
import sys
import types

import pytest

from trajevo.agents.deployment import ASSETS

sys.path.insert(0, str(ASSETS / "harness"))
import trajevo_verify  # noqa: E402


def judge_replies(monkeypatch, tmp_path, replies):
    """The judge model scripted: it answers `replies` in turn and keeps the prompts it was sent."""
    prompts = []

    class Model:
        def __init__(self, settings):
            pass

        def user(self, text):
            prompts.append(text)
            return {"role": "user", "content": text}

        def complete(self, system, messages, tools):
            return types.SimpleNamespace(text=replies.pop(0))

    monkeypatch.setitem(sys.modules, "model", types.SimpleNamespace(Model=Model))
    for name in ("JUDGE_BASE_URL", "JUDGE_MODEL", "JUDGE_API_KEY"):
        monkeypatch.setenv(name, "x")
    (tmp_path / "result.json").write_text(json.dumps({"final_answer": "Bye!", "replies": ["Your refund is on hold.", "Bye!"]}),
                                          encoding="utf-8")
    monkeypatch.setattr(trajevo_verify, "OUT", tmp_path)
    return prompts


def test_the_judge_reads_the_final_answer_or_any_text_it_is_given(monkeypatch, tmp_path):
    prompts = judge_replies(monkeypatch, tmp_path, ['{"pass": true, "reason": "ok"}', '{"pass": false, "reason": "no"}'])
    assert trajevo_verify.judge("Q", "C") == (True, "ok") and prompts[-1].endswith("Answer:\nBye!")
    body = trajevo_verify.replies()
    assert trajevo_verify.judge("Q", "C", body) == (False, "no") and "Your refund is on hold." in prompts[-1]


def test_a_judge_reply_without_a_verdict_is_asked_again_once_then_raises(monkeypatch, tmp_path):
    judge_replies(monkeypatch, tmp_path, ["I think it passes.", '{"pass": true, "reason": "ok"}'])
    assert trajevo_verify.judge("Q", "C") == (True, "ok")
    judge_replies(monkeypatch, tmp_path, ["no json", "still none"])
    with pytest.raises(ValueError):
        trajevo_verify.judge("Q", "C")


def test_a_verdict_that_is_not_true_or_false_is_unusable(monkeypatch, tmp_path):
    judge_replies(monkeypatch, tmp_path, ['{"pass": "false", "reason": "no"}', '{"pass": false, "reason": "no"}'])
    assert trajevo_verify.judge("Q", "C") == (False, "no")  # asked again, not read as a pass


def test_initial_baseline_and_unchanged_except_helpers(monkeypatch, tmp_path):
    out, init = tmp_path / "out", tmp_path / "out" / ".initial"
    init.mkdir(parents=True)
    base = {"entries": {"EX-1": {"status": "OPEN"}, "EX-2": {"status": "OPEN"}},
            "items": [{"id": "I1", "v": 1}, {"id": "I2", "v": 2}]}
    after = {"entries": {"EX-1": {"status": "CLEARED"}, "EX-2": {"status": "OPEN"}},
             "items": [{"id": "I1", "v": 9}, {"id": "I2", "v": 2}]}
    (init / "ledger.json").write_text(json.dumps(base), encoding="utf-8")
    (out / "ledger.json").write_text(json.dumps(after), encoding="utf-8")
    (init / "untouched.json").write_text(json.dumps({"a": 1}), encoding="utf-8")
    (out / "untouched.json").write_text(json.dumps({"a": 1}), encoding="utf-8")
    monkeypatch.setattr(trajevo_verify, "OUT", out)
    monkeypatch.setattr(trajevo_verify, "INITIAL", init)

    assert trajevo_verify.initial("ledger.json") == base
    assert trajevo_verify.unchanged("untouched.json") is True
    assert trajevo_verify.unchanged("ledger.json") is False
    assert trajevo_verify.unchanged_except("ledger.json", ["EX-1"], section="entries") == (True, [])
    assert trajevo_verify.unchanged_except("ledger.json", [], section="entries") == (False, ["EX-1"])
    assert trajevo_verify.unchanged_except("ledger.json", ["I1"], section="items") == (True, [])
    assert trajevo_verify.unchanged_except("ledger.json", ["I2"], section="items") == (False, ["I1"])
