"""The judge's review: what it reads, which criteria block a task, and the nearest originals."""
import json

from conftest import config, run_at
from trajevo.core.fsutil import write_json
from trajevo.core.state import tree_digest
from trajevo.production import references
from trajevo.production.review import CRITERIA, material, parse_review


def with_originals(tmp_path):
    store = run_at(tmp_path)
    texts = store.root / "references/texts"
    texts.mkdir(parents=True)
    (texts / "refund.txt").write_text("Refund a duplicated card charge for a customer after checking the dispute window.", encoding="utf-8")
    (texts / "hiring.txt").write_text("Schedule interviews for the shortlisted candidates and send calendar invites.", encoding="utf-8")
    write_json(store.root / "references/scope.json", {"status": "ready", "reason": "t", "sha256": tree_digest(texts)})
    return store


def test_the_closest_originals_come_first(tmp_path):
    store = with_originals(tmp_path)
    ranked = references.nearest(store, "A customer was charged twice; refund the duplicated card charge.", 2)
    assert [name for name, _, _ in ranked] == ["refund.txt", "hiring.txt"] and ranked[0][1] > ranked[1][1]
    assert references.nearest(store, "anything", 0) == []


def test_the_judge_sees_the_task_its_tools_and_the_nearest_originals(tmp_path):
    store = with_originals(tmp_path)
    task = tmp_path / "task"
    (task / "tests").mkdir(parents=True)
    (task / "instruction.md").write_text("Refund the customer charged twice this week.")
    (task / "tests/verify.py").write_text("print('check')")
    text = material(store, config(review={"nearest_originals": 1}), task, "harness",
                    {"agent": [{"name": "cards_refund", "description": "Refund a charge"}]}, {"mode": "tool_calling", "system_prompt": "You help."})
    assert "cards_refund" in text and "tests/verify.py" in text and "original refund.txt" in text and "hiring.txt" not in text


def test_only_the_required_criteria_reject():
    answers = {name: {"outcome": "pass", "explanation": "fine"} for name in CRITERIA}
    feedback = parse_review(json.dumps({**answers, "language": {"outcome": "fail", "explanation": "mixed"}}), ["behavior_in_tests"])
    assert feedback["passed"] and feedback["feedback"][0]["criterion"] == "language"
    blocking = parse_review(json.dumps({**answers, "behavior_in_tests": {"outcome": "fail", "explanation": "one wording"}}), ["behavior_in_tests"])
    assert not blocking["passed"] and blocking["failed"][0]["criterion"] == "behavior_in_tests"
    assert not parse_review("not json", [])["graded"]
    assert not parse_review(json.dumps({**answers, "language": {}}), [])["graded"]


def test_the_originals_keep_their_room_when_the_task_is_long(tmp_path):
    store = with_originals(tmp_path)
    task = tmp_path / "task"
    (task / "seed").mkdir(parents=True)
    (task / "instruction.md").write_text("Refund the customer charged twice this week.")
    (task / "seed/ledger.json").write_text("refund " * 20000)
    text = material(store, config(review={"nearest_originals": 1}), task, "harness", None, None)
    assert "original refund.txt" in text and "characters of the task's files omitted" in text and len(text) <= 60_000
