"""`trajevo submit`: the checks before anything is bought, the stages, their reuse and the report."""
import json
from pathlib import Path
import shutil

import pytest

from conftest import FIXTURES, config, run_at
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import read_json, write_json
from trajevo.production import ledger
from trajevo.production import submit as submit_module
from trajevo.production.review import parse_review
from trajevo.production.submit import Submission

TOOLS = {"agent": [{"name": n, "description": "", "inputSchema": {}} for n in ("ops_list_entries", "ops_update_entry", "ops_send_notice")],
         "user": [{"name": "customer_confirm", "description": "", "inputSchema": {}}]}


def workspace(store):
    work = store.workspace("ops")
    shutil.copytree(FIXTURES / "harness/ledger-env", work / "environment")
    shutil.copytree(FIXTURES / "harness/clear-duplicates", work / "tasks/clear-duplicates")
    solution = {"steps": [{"tool": "ops_update_entry", "arguments": {"entry_id": "EX-7", "status": "CLEARED"}}]}
    write_json(work / "tasks/clear-duplicates/solution.json", solution)
    return work


class Fake:
    """The paid stages, scripted: what each would return and how often it was bought."""
    def __init__(self, monkeypatch, sub, outcomes):
        self.bought, self.outcomes = [], outcomes

        async def nothing():
            return None

        async def tools(environment, data):
            return TOOLS

        async def review(store, cfg, deployment, key, task, track, tools, settings, required=None):
            self.required = required
            saved = store.root / "evaluations" / key / "review.json"
            if saved.is_file():
                return read_json(saved)
            self.bought.append("review")
            result = self.outcomes.get("review") or {"graded": True, "passed": True, "failed": [], "feedback": []}
            write_json(saved, result)
            return result

        async def trial(key, name, task, environment_dir, environment, settings, mode, role="solver"):
            saved = store_root(sub) / "evaluations" / key / f"{name}.json"
            if saved.is_file() and read_json(saved).get("graded"):
                return read_json(saved)
            self.bought.append(name)
            self.roles = {**getattr(self, "roles", {}), name: role}
            outcome = self.outcomes[name]
            result = outcome.pop(0) if isinstance(outcome, list) else outcome
            write_json(saved, {**result, "trial": str(saved.parent / name)})
            if result.get("graded"):
                ledger.record(sub.store, key, name, saved)
            return read_json(saved)

        monkeypatch.setattr(sub, "gateway", nothing)
        monkeypatch.setattr(sub.trials, "tools", tools)
        monkeypatch.setattr(sub.trials, "trial", trial)
        monkeypatch.setattr(submit_module, "review", review)
        monkeypatch.setattr(submit_module, "trajectory", lambda attempt, cfg, secrets, loaded=None, track="harbor": ([{"messages": []}], []))
        monkeypatch.setattr(submit_module, "BACKOFF_S", 0)


def store_root(sub):
    return sub.store.root


PASS = {"graded": True, "passed": True, "score": 1}
FAIL = {"graded": True, "passed": False, "score": 0}


async def test_an_accepted_task_is_never_bought_again(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": {**PASS, "agent_tool_calls": 6}})
    report = await sub.submit("ops", work / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and fake.bought == ["review", "oracle", "nop", "solver-001"]
    assert "solver 001: passed" in report["text"] and "1 accepted of 2" in report["text"]
    sub2 = Submission(store, config())
    fake2 = Fake(monkeypatch, sub2, {})
    again = await sub2.submit("ops", work / "tasks/clear-duplicates")
    assert again["status"] == "accepted" and fake2.bought == []
    assert ledger.trusted(store)[1] == [] and len(ledger.accepted(store)) == 1


async def test_an_unscored_stage_is_retried_and_finished_stages_are_kept(tmp_path, monkeypatch):
    store = run_at(tmp_path, config(budget={"infrastructure_retries": 1}))
    work = workspace(store)
    sub = Submission(store, config(budget={"infrastructure_retries": 1}))
    down = {"graded": False, "passed": False, "problem": "HTTP 502 from the model service"}
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": [down, down]})
    report = await sub.submit("ops", work / "tasks/clear-duplicates")
    assert report["status"] == "unscored" and fake.bought.count("solver-001") == 2
    assert "Submit the same task again" in report["text"]
    sub2 = Submission(store, config())
    fake2 = Fake(monkeypatch, sub2, {"solver-001": PASS})
    again = await sub2.submit("ops", work / "tasks/clear-duplicates")
    assert again["status"] == "accepted" and fake2.bought == ["solver-001"]  # review, oracle and nop are kept


async def test_review_blocking_and_feedback_criteria(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    verdict = parse_review(json.dumps({name: {"outcome": "pass", "explanation": "ok"} for name in submit_module.review.__globals__["CRITERIA"]}
                                      | {"realistic_materials": {"outcome": "fail", "explanation": "test-style names"}}),
                           config().review.required)
    assert verdict["passed"] and verdict["feedback"][0]["criterion"] == "realistic_materials"
    blocked = parse_review(json.dumps({name: {"outcome": "fail" if name == "not_a_variant" else "pass", "explanation": "x"}
                                       for name in submit_module.review.__globals__["CRITERIA"]}), config().review.required)
    fake = Fake(monkeypatch, sub, {"review": blocked})
    report = await sub.submit("ops", work / "tasks/clear-duplicates")
    assert report["status"] == "rejected" and fake.bought == ["review"] and "not_a_variant (blocking)" in report["text"]
    assert not parse_review('{"language": {"outcome": "FAIL"}}', [])["graded"]


async def test_copies_of_the_originals_are_refused_before_anything_is_bought(tmp_path, monkeypatch):
    original = ("Clear every open duplicate debit in the exception ledger and send each affected customer a notice "
                "with the entry ID and the amount. Leave other kinds of entries as they are, including refunds and "
                "chargebacks that are still pending with the card network until the end of the month.")
    store = run_at(tmp_path, references={"status": "ready", "reason": "t", "sha256": ""})
    texts = store.root / "references/texts"
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(original, encoding="utf-8")
    from trajevo.core.state import tree_digest
    write_json(store.root / "references/scope.json", {"status": "ready", "reason": "t", "sha256": tree_digest(texts)})
    work = workspace(store)
    (work / "tasks/clear-duplicates/instruction.md").write_text(original, encoding="utf-8")
    sub = Submission(store, config())
    fake = Fake(monkeypatch, sub, {})
    report = await sub.submit("ops", work / "tasks/clear-duplicates")
    assert report["status"] == "rejected" and fake.bought == [] and "copy check failed" in report["text"]


async def test_the_producers_mistakes_are_reported_at_once(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {})
    write_json(work / "tasks/clear-duplicates/task.json", {"mode": "tool_calling", "system_prompt": "x"})
    with pytest.raises(ConfigError, match="unknown fields"):
        await sub.submit("ops", work / "tasks/clear-duplicates")
    write_json(work / "tasks/clear-duplicates/task.json", {"mode": "tool_calling", "tools": ["ops_wire_money"]})
    with pytest.raises(ConfigError, match="no agent tools"):
        await sub.submit("ops", work / "tasks/clear-duplicates")
    write_json(work / "tasks/clear-duplicates/task.json", {"mode": "tool_calling"})
    (work / "environment/Dockerfile").write_text("FROM scratch\n")
    with pytest.raises(ConfigError, match="no Dockerfile"):
        await sub.submit("ops", work / "tasks/clear-duplicates")
    (work / "environment/Dockerfile").unlink()
    with pytest.raises(ConfigError, match="no direction"):
        await sub.submit("elsewhere", work / "tasks/clear-duplicates")
    assert store.submissions() == {}


async def test_a_revision_supersedes_an_earlier_accepted_one(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    for instruction in ("first wording", "second wording"):
        sub = Submission(store, config())
        Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
        (work / "tasks/clear-duplicates/instruction.md").write_text(f"Clear every open duplicate debit, {instruction}.")
        assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"
    assert len(store.submissions()) == 2 and len(ledger.accepted(store)) == 1


async def test_a_kept_verdict_is_recorded_if_a_crash_lost_it_and_refused_if_edited(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub.submit("ops", work / "tasks/clear-duplicates")
    (store.root / "ledger.jsonl").unlink()  # as if the process died before recording anything
    assert ledger.accepted(store) == {}
    sub2 = Submission(store, config())
    fake2 = Fake(monkeypatch, sub2, {})
    again = await sub2.submit("ops", work / "tasks/clear-duplicates")
    assert again["status"] == "accepted" and len(ledger.accepted(store)) == 1 and fake2.bought == []
    path = store.root / "submissions" / f"{report['key']}.json"
    write_json(path, {**read_json(path), "note": "edited"})
    sub3 = Submission(store, config())
    Fake(monkeypatch, sub3, {})
    with pytest.raises(ConfigError, match="changed after the host wrote it"):
        await sub3.submit("ops", work / "tasks/clear-duplicates")
    assert ledger.accepted(store) == {}


async def test_the_evaluation_budget_admits_new_submissions_only(tmp_path, monkeypatch):
    cfg = config(budget={"evaluations": 1})
    store = run_at(tmp_path, cfg)
    work = workspace(store)
    sub = Submission(store, cfg)
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"
    assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"  # its verdict, not a new one
    (work / "tasks/clear-duplicates/instruction.md").write_text("Clear every open duplicate debit, reworded.")
    with pytest.raises(ConfigError, match="budget.evaluations"):
        await sub.submit("ops", work / "tasks/clear-duplicates")


def test_only_a_live_process_counts_as_evaluating(tmp_path):
    import os
    import subprocess
    import sys
    from trajevo.production.submit import evaluating
    store = run_at(tmp_path)
    finished = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, text=True)
    store.save_submission("ops-a-1", {"direction": "ops", "task": "a", "status": "evaluating", "pid": int(finished.stdout)})
    store.save_submission("ops-b-1", {"direction": "ops", "task": "b", "status": "evaluating", "pid": os.getpid()})
    assert evaluating(store) == ["ops-b-1"]


async def test_a_request_that_repeats_another_accepted_task_is_refused(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"
    shutil.copytree(work / "tasks/clear-duplicates", work / "tasks/clear-duplicates-again")
    sub2 = Submission(store, config())
    fake = Fake(monkeypatch, sub2, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub2.submit("ops", work / "tasks/clear-duplicates-again")
    assert report["status"] == "rejected" and fake.bought == [] and "repeats an accepted task" in report["text"]
    (work / "tasks/clear-duplicates/instruction.md").write_text("Clear every open duplicate debit, and notify the customer.")
    sub3 = Submission(store, config())
    Fake(monkeypatch, sub3, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    assert (await sub3.submit("ops", work / "tasks/clear-duplicates"))["siblings"]["passed"]  # its own revision is no repeat


async def test_a_task_an_earlier_run_accepted_is_not_made_again(tmp_path, monkeypatch):
    from trajevo.production.library import Library
    first = run_at(tmp_path, name="first")
    work = workspace(first)
    sub = Submission(first, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"
    Library(tmp_path).add(first.root)
    second = run_at(tmp_path, name="second")
    again = workspace(second)
    shutil.copytree(again / "tasks/clear-duplicates", again / "tasks/clear-duplicates-anew")
    sub2 = Submission(second, config())
    fake = Fake(monkeypatch, sub2, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub2.submit("ops", again / "tasks/clear-duplicates-anew")
    assert report["status"] == "rejected" and fake.bought == [] and "accepted in run first" in report["text"]
    seed = next(item["id"] for item in Library(tmp_path).items("task"))
    key, meta, _ = await sub2.hand_in("ops", again / "tasks/clear-duplicates")
    assert submit_module.siblings(second, config(), second.root / "tasks" / key, {**meta, "seed": seed})["passed"]


async def test_a_task_name_belongs_to_the_assignment_that_first_handed_it_in(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a001")
    assert report["assignment"] == "ops-a001"
    (work / "tasks/clear-duplicates/instruction.md").write_text("Clear duplicate debits from last week only.")
    with pytest.raises(ConfigError, match="belongs to assignment ops-a001"):
        await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a002")


async def test_checking_a_harbor_task_runs_reference_and_nop_without_counting(tmp_path, monkeypatch):
    from test_harbor import task_at
    from trajevo import cli
    store = run_at(tmp_path)
    task = task_at(store.workspace("ops") / "ops-a001" / "tasks" / "audit")
    ran = []

    async def job(self, key, task_dir, name, root=None):
        ran.append((name, root))
        return {"graded": True, "passed": name == "oracle", "trial": str(root / name)}

    async def nothing(*args):
        return None

    monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.job", job)
    monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.preflight", nothing)
    monkeypatch.setattr("trajevo.production.submit.Submission.gateway", nothing)
    monkeypatch.setattr("trajevo.evaluation.harbor.validate_task", lambda task_dir, cfg, images=(): None)
    target = store.root / "private/checks/ops-1"
    result = await cli.check_harbor(store, config(), task, target)
    assert result["problems"] == [] and [name for name, _ in ran] == ["oracle", "nop"] and all(root == target for _, root in ran)
    assert (target / "task/instruction.md").is_file() and store.submissions() == {} and not (store.root / "ledger.jsonl").exists()

    async def broken_nop(self, key, task_dir, name, root=None):
        return {"graded": name == "oracle", "passed": name == "oracle", "problem": "docker failed", "trial": str(root / name)}

    monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.job", broken_nop)
    again = await cli.check_harbor(store, config(), task, store.root / "private/checks/ops-2")
    assert again["problems"] == ["doing nothing could not be judged: docker failed"]


async def test_two_evaluations_of_one_request_cannot_both_be_accepted(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    shutil.copytree(work / "tasks/clear-duplicates", work / "tasks/twin")
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    first = await sub.hand_in("ops", work / "tasks/clear-duplicates")
    second = await sub.hand_in("ops", work / "tasks/twin")
    for key, meta, _ in (first, second):  # both pass the duplicate check before either is accepted
        assert submit_module.siblings(store, config(), store.root / "tasks" / key, meta)["passed"]
    assert (await sub.run(*first))["status"] == "accepted"
    late = await sub.run(*second)
    assert late["status"] == "rejected" and "repeats" in late["text"] and len(ledger.accepted(store)) == 1


async def test_a_task_name_is_reserved_when_handed_in(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {})
    await sub.hand_in("ops", work / "tasks/clear-duplicates", assignment="ops-a001")  # nothing evaluated yet
    with pytest.raises(ConfigError, match="belongs to assignment ops-a001"):
        await sub.hand_in("ops", work / "tasks/clear-duplicates", assignment="ops-a002")


async def test_a_derived_task_runs_on_its_parents_world_and_is_not_judged_as_a_variant(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    store.data["assignments"]["ops-a001"] = {"id": "ops-a001", "direction": "ops", "kind": "build", "status": "running"}
    store.save()
    sub = Submission(store, config())
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    parent = await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a001")  # the direction's world
    assert parent["status"] == "accepted" and fake.required == config().review.required
    store.data["assignments"]["ops-a002"] = {"id": "ops-a002", "direction": "ops", "kind": "derive", "status": "running",
                                             "parent": parent["key"], "parent_task": "clear-duplicates", "track": "harness"}
    store.save()
    derived = store.workspace("ops") / "ops-a002"
    shutil.copytree(work / "tasks/clear-duplicates", derived / "tasks/clear-duplicates-a002")
    shutil.copytree(work / "environment", derived / "environment")
    (derived / "environment/system.md").write_text("A changed world.", encoding="utf-8")
    (derived / "tasks/clear-duplicates-a002/instruction.md").write_text(
        "Clear every open duplicate debit from the October statement and tell me which entries changed.", encoding="utf-8")
    steps = read_json(derived / "tasks/clear-duplicates-a002/solution.json")["steps"]
    write_json(derived / "tasks/clear-duplicates-a002/solution.json",
               {"steps": [*steps, {"tool": "ops_send_notice", "arguments": {"entry_id": "EX-7"}}]})
    sub2 = Submission(store, config())
    fake2 = Fake(monkeypatch, sub2, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub2.submit("ops", derived / "tasks/clear-duplicates-a002", derived / "environment", assignment="ops-a002")
    assert report["status"] == "accepted" and fake2.required == ["behavior_in_task_description", "behavior_in_tests"]
    assert store.submission(report["key"])["environment"] == parent["environment"]  # the copy's change has no effect


def test_the_runs_base_images_are_approved_for_its_harbor_tasks(tmp_path):
    from test_harbor import task_at
    from trajevo.evaluation.harbor import validate_task
    task = task_at(tmp_path / "work/tasks/audit")
    (task / "environment/Dockerfile").write_text("FROM trajevo-base-abc-ops:0123456789ab\nCOPY data.csv /app/\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        validate_task(task, config())
    validate_task(task, config(), {"trajevo-base-abc-ops:0123456789ab"})


async def test_base_build_freezes_the_context_and_names_the_image(tmp_path, monkeypatch):
    from trajevo import cli
    from trajevo.production.assignments import bases
    store = run_at(tmp_path)
    store.data["assignments"]["ops-a001"] = {"id": "ops-a001", "direction": "ops", "kind": "build", "status": "running"}
    store.save()
    base = store.workspace("ops") / "base"
    base.mkdir(parents=True)
    (base / "Dockerfile").write_text("FROM trajevo-runtime:24.04\nCOPY ledger.csv /app/\n", encoding="utf-8")
    (base / "ledger.csv").write_text("id,amount\n1,10\n", encoding="utf-8")
    built = []

    async def docker(argv, **kwargs):
        built.append(argv)
        return ""

    monkeypatch.setattr("trajevo.core.process.run", docker)
    monkeypatch.setenv("TRAJEVO_RUN", "run")
    monkeypatch.setenv("TRAJEVO_ASSIGNMENT", "ops-a001")
    first = await cli.base_command(tmp_path)
    again = await cli.base_command(tmp_path)
    assert first == again and first["tag"].startswith(f"trajevo-base-{store.data['id']}-ops:") and len(built) == 1
    assert (Path(first["context"]) / "ledger.csv").is_file() and [item["tag"] for item in bases(store, "ops")] == [first["tag"]]
    monkeypatch.setenv("TRAJEVO_ASSIGNMENT", "ops-a009")
    with pytest.raises(ConfigError, match="build assignments"):
        await cli.base_command(tmp_path)


async def test_a_task_that_repeats_another_accepted_solution_is_refused(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    work = workspace(store)
    sub = Submission(store, config())
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    assert (await sub.submit("ops", work / "tasks/clear-duplicates"))["status"] == "accepted"
    shutil.copytree(work / "tasks/clear-duplicates", work / "tasks/reworded")
    (work / "tasks/reworded/instruction.md").write_text(
        "Our October statement shows a debit twice; settle that properly and confirm when the books are right.", encoding="utf-8")
    sub2 = Submission(store, config())
    fake = Fake(monkeypatch, sub2, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub2.submit("ops", work / "tasks/reworded")
    assert report["status"] == "rejected" and "reference solution is the accepted task clear-duplicates" in report["text"]
    assert fake.bought == []



async def test_an_assignment_hands_in_no_more_than_its_revisions(tmp_path, monkeypatch):
    cfg = config(assignments={"max_revisions": 1})
    store = run_at(tmp_path, cfg)
    work = workspace(store)
    store.data["assignments"]["ops-a001"] = {"id": "ops-a001", "direction": "ops", "kind": "build", "status": "running"}
    store.save()
    sub = Submission(store, cfg)
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": FAIL})
    first = await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a001")
    assert first["status"] == "rejected"
    assert (await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a001"))["key"] == first["key"]  # the same one
    (work / "tasks/clear-duplicates/instruction.md").write_text("Clear duplicate debits from last week only.", encoding="utf-8")
    with pytest.raises(ConfigError, match="handed in its 1 revisions"):
        await sub.submit("ops", work / "tasks/clear-duplicates", assignment="ops-a001")


def test_revisions_handed_in_at_once_cannot_pass_the_limit_together(tmp_path):
    from trajevo.production.assignments import reserve_revision
    store = run_at(tmp_path)
    reserve_revision(store, "ops-a001", "k1", 2)
    reserve_revision(store, "ops-a001", "k2", 2)  # both still evaluating
    reserve_revision(store, "ops-a001", "k2", 2)  # the same one again is no new revision
    with pytest.raises(ConfigError, match="handed in its 2 revisions"):
        reserve_revision(store, "ops-a001", "k3", 2)
    store.save_submission("k1", {"direction": "ops", "task": "t", "status": "unscored", "assignment": "ops-a001"})
    reserve_revision(store, "ops-a001", "k3", 2)  # an unscored one gives its place back



STUDENT = config(roles={"student": {"model": "qwen3.5-35b-a3b"}})


async def test_without_a_student_nothing_more_is_bought(tmp_path, monkeypatch):
    store = run_at(tmp_path)
    sub = Submission(store, config())
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and "student" not in report and not any(n.startswith("student") for n in fake.bought)


async def test_a_task_the_student_finds_hard_counts_with_its_pass_rate(tmp_path, monkeypatch):
    from trajevo.production import assignments
    store = run_at(tmp_path, STUDENT)
    sub = Submission(store, STUDENT)
    tries = [PASS, FAIL, FAIL, FAIL]
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS,
                                   **{f"student-{i:03}": tries[i - 1] for i in range(1, 5)}})
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and fake.bought[-4:] == [f"student-{i:03}" for i in range(1, 5)]
    assert {fake.roles[f"student-{i:03}"] for i in range(1, 5)} == {"student"} and fake.roles["solver-001"] == "solver"
    assert report["student"]["pass_rate"] == 0.25 and not report["student"]["easy"] and "uncounted" not in report
    assert "passed 1 of 4 tries" in report["text"]
    assert len(assignments.made(store, assignments.pool(store)["ops"])) == 1


async def test_a_task_the_student_finds_easy_stays_a_parent_but_does_not_count(tmp_path, monkeypatch):
    from trajevo.data.export import collect
    from trajevo.production import assignments
    store = run_at(tmp_path, STUDENT)
    sub = Submission(store, STUDENT)
    monkeypatch.setattr("trajevo.data.export.trajectory", lambda *a, **k: ([{"messages": [], "tools": []}], []))
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS, **{f"student-{i:03}": PASS for i in range(1, 5)}})
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and report["student"]["easy"] and "4 of 4" in report["uncounted"]
    assert "does not count" in report["text"] and "harder" in report["text"]
    members = assignments.pool(store)["ops"]
    assert len(members) == 1 and assignments.made(store, members) == []  # a parent, not one of the run's tasks
    records, _, rejected, _ = collect(store, STUDENT)
    assert records == [] and rejected["easy for the student"] == 1


async def test_a_student_easy_task_may_count_when_configured(tmp_path, monkeypatch):
    cfg = config(roles={"student": {"model": "qwen3.5-35b-a3b"}}, student={"easy": "counted"})
    store = run_at(tmp_path, cfg)
    sub = Submission(store, cfg)
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS, **{f"student-{i:03}": PASS for i in range(1, 5)}})
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and report["student"]["easy"] and "uncounted" not in report


async def test_a_student_try_lost_to_a_service_leaves_the_task_unscored_until_handed_in_again(tmp_path, monkeypatch):
    cfg = config(roles={"student": {"model": "qwen3.5-35b-a3b"}}, student={"attempts": 2}, budget={"infrastructure_retries": 0})
    store = run_at(tmp_path, cfg)
    sub = Submission(store, cfg)
    down = {"graded": False, "passed": False, "problem": "HTTP 502"}
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS, "student-001": FAIL, "student-002": down})
    task = workspace(store) / "tasks/clear-duplicates"
    assert (await sub.submit("ops", task))["status"] == "unscored"
    sub2 = Submission(store, cfg)
    fake = Fake(monkeypatch, sub2, {"student-002": FAIL})
    again = await sub2.submit("ops", task)
    assert again["status"] == "accepted" and fake.bought == ["student-002"] and again["student"]["pass_rate"] == 0.0


RL = config(mode="rl", roles={"student": {"model": "qwen3.5-35b-a3b"}})


def test_rl_mode_needs_a_student_and_a_band_in_order():
    with pytest.raises(ValueError, match="roles.student"):
        config(mode="rl")
    with pytest.raises(ValueError, match="rl_pass_rates"):
        config(student={"rl_pass_rates": [0.8, 0.2]})


async def test_an_rl_run_takes_harbor_tasks_only(tmp_path, monkeypatch):
    store = run_at(tmp_path, RL)
    sub = Submission(store, RL)
    fake = Fake(monkeypatch, sub, {})
    with pytest.raises(ConfigError, match="Harbor tasks only"):
        await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert fake.bought == []


@pytest.mark.parametrize("passes, verdict, counts", [(0, "too_hard", False), (1, "fits", True), (3, "fits", True), (4, "too_easy", False)])
def test_an_rl_task_counts_when_the_student_passes_it_sometimes(passes, verdict, counts):
    tries = [PASS] * passes + [FAIL] * (4 - passes)
    summary = submit_module.student_summary(tries, RL)
    assert summary["verdict"] == verdict and (submit_module.uncounted(summary, RL) is None) == counts


def test_an_rl_task_the_student_never_solves_asks_for_an_easier_one():
    summary = submit_module.student_summary([FAIL] * 4, RL)
    text = submit_module.render("k", {"task": "t", "track": "harbor", "status": "accepted", "student": summary,
                                      "uncounted": submit_module.uncounted(summary, RL), "progress": {}})
    assert "never solved it" in text and "easier" in text and "solver must still pass" in text


def test_the_rl_export_lists_tasks_and_every_student_try(tmp_path):
    from trajevo.data.export import rl_data
    store = run_at(tmp_path, RL)
    tries = [{**PASS, "log": str(tmp_path / "missing.jsonl")}, {**FAIL, "log": str(tmp_path / "missing.jsonl")}]
    store.save_submission("ops-t-1", {"direction": "ops", "task": "t", "track": "harbor", "status": "accepted",
                                      "student": submit_module.student_summary(tries, RL)})
    tasks, rollouts, issues = rl_data(store, RL, ["ops-t-1"])
    assert tasks == [{"task": "ops-t-1", "path": "tasks/ops-t-1", "direction": "ops", "track": "harbor",
                      "student_model": "qwen3.5-35b-a3b", "tries": 2, "passed": 1, "pass_rate": 0.5}]
    assert [r["reward"] for r in rollouts] == [1, 0] and issues["missing recorded model context"] == 2


def test_an_rl_band_no_pass_rate_can_reach_is_refused():
    with pytest.raises(ValueError, match="holds no pass rate"):
        config(mode="rl", roles={"student": {"model": "s"}}, student={"attempts": 1})
    with pytest.raises(ValueError, match="holds no pass rate"):
        config(mode="rl", roles={"student": {"model": "s"}}, student={"attempts": 2, "rl_pass_rates": [0.3, 0.4]})
    config(mode="rl", roles={"student": {"model": "s"}}, student={"attempts": 2})  # 1 of 2 is within 0.25-0.75


def test_an_rl_rollout_with_a_credential_in_its_context_keeps_its_reward_but_not_its_context(tmp_path, monkeypatch):
    from trajevo.data import export
    store = run_at(tmp_path, RL)
    store.save_submission("ops-t-1", {"direction": "ops", "task": "t", "track": "harbor", "status": "accepted",
                                      "student": submit_module.student_summary([PASS, FAIL], RL)})
    leaked = [{"messages": [{"role": "tool", "content": "sk-secret"}]}]
    monkeypatch.setattr(export, "trajectory", lambda *a, **k: (leaked, ["credential in model context"]))
    _, rollouts, issues = export.rl_data(store, RL, ["ops-t-1"])
    assert [r["segments"] for r in rollouts] == [[], []] and [r["reward"] for r in rollouts] == [1, 0]
    assert "credential in model context" in rollouts[0]["problems"]


def test_an_rl_export_holds_every_counted_task_whatever_became_of_its_solver_trajectory(tmp_path, monkeypatch):
    from test_assignments import accept
    from trajevo.data import export
    store = run_at(tmp_path, RL)
    key = accept(store, "ops", "audit", at=1, track="harbor")
    item = store.submission(key)
    item["student"] = submit_module.student_summary([PASS, FAIL, FAIL, FAIL], RL)
    store.save_submission(key, item)
    from trajevo.production import ledger as ledger_module
    ledger_module.record(store, key, "submission", store.root / "submissions" / f"{key}.json")
    monkeypatch.setattr(export, "trajectory", lambda *a, **k: ([], ["model recording changed after evaluation"]))
    summary = export.export_run(store, RL)
    out = store.root / "export"
    assert summary["n_trajectories"] == 0 and summary["rl_tasks"] == 1  # no SFT trajectory, still an RL task
    assert (out / "tasks" / key).is_dir() and json.loads((out / "rl_tasks.jsonl").read_text(encoding="utf-8"))["task"] == key
