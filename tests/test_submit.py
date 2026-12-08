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
            saved = store.layout.evaluations / key / "review.json"
            if saved.is_file():
                return read_json(saved)
            self.bought.append("review")
            result = self.outcomes.get("review") or {"graded": True, "passed": True, "failed": [], "feedback": []}
            write_json(saved, result)
            return result

        async def trial(key, name, task, environment_dir, environment, settings, mode, role="solver"):
            saved = sub.store.layout.evaluations / key / f"{name}.json"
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
        monkeypatch.setattr(submit_module, "make_record", lambda attempt, cfg, secrets, loaded, track: (
            {"fingerprint": attempt.get("trial", "f"), "segments": [{"messages": []}], "tokens": None}, []))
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
    texts = store.layout.reference_texts
    texts.mkdir(parents=True)
    (texts / "original.txt").write_text(original, encoding="utf-8")
    from trajevo.core.state import tree_digest
    write_json(store.layout.references / "scope.json", {"status": "ready", "reason": "t", "sha256": tree_digest(texts)})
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
    (store.layout.ledger).unlink()  # as if the process died before recording anything
    assert ledger.accepted(store) == {}
    sub2 = Submission(store, config())
    fake2 = Fake(monkeypatch, sub2, {})
    again = await sub2.submit("ops", work / "tasks/clear-duplicates")
    assert again["status"] == "accepted" and len(ledger.accepted(store)) == 1 and fake2.bought == []
    path = store.layout.submissions / f"{report['key']}.json"
    write_json(path, {**read_json(path), "note": "edited"})
    sub3 = Submission(store, config())
    Fake(monkeypatch, sub3, {})
    with pytest.raises(ConfigError, match="changed after the host wrote it"):
        await sub3.submit("ops", work / "tasks/clear-duplicates")
    assert ledger.accepted(store, ledger.trusted(store, files=True)[0]) == {}  # and a final export leaves it out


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
    assert submit_module.siblings(second, config(), second.layout.tasks / key, {**meta, "seed": seed})["passed"]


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
    target = store.layout.checks / "ops-1"
    result = await cli.check_harbor(store, config(), task, target)
    assert result["problems"] == [] and [name for name, _ in ran] == ["oracle", "nop"] and all(root == target for _, root in ran)
    assert (target / "task/instruction.md").is_file() and store.submissions() == {} and not (store.layout.ledger).exists()

    async def broken_nop(self, key, task_dir, name, root=None):
        return {"graded": name == "oracle", "passed": name == "oracle", "problem": "docker failed", "trial": str(root / name)}

    monkeypatch.setattr("trajevo.evaluation.harbor.Harbor.job", broken_nop)
    again = await cli.check_harbor(store, config(), task, store.layout.checks / "ops-2")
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
        assert submit_module.siblings(store, config(), store.layout.tasks / key, meta)["passed"]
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



THREE = config(harness={"attempts": 3})


async def test_the_models_tries_run_at_once_and_their_pass_rate_labels_the_task(tmp_path, monkeypatch):
    import asyncio
    from trajevo.production import assignments
    store = run_at(tmp_path, THREE)
    sub = Submission(store, THREE)
    fake = Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS, "solver-002": FAIL, "solver-003": PASS})
    scripted, running, most = sub.trials.trial, 0, 0

    async def slow(*args, **kwargs):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return await scripted(*args, **kwargs)

    monkeypatch.setattr(sub.trials, "trial", slow)
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert most == 3 and sorted(fake.bought) == ["nop", "oracle", "review", "solver-001", "solver-002", "solver-003"]
    assert report["status"] == "accepted" and "uncounted" not in report  # SFT asks nothing of the pass rate by default
    assert report["difficulty"] == {"model": THREE.role("solver").model, "tries": 3, "passed": 2, "pass_rate": 2 / 3, "verdict": None}
    assert "passed 2 of 3 tries" in report["text"] and len(assignments.made(store, assignments.pool(store)["ops"])) == 1


async def test_a_task_the_model_passes_too_often_stays_a_parent_but_does_not_count(tmp_path, monkeypatch):
    from trajevo.data.export import collect
    from trajevo.production import assignments
    cfg = config(harness={"attempts": 3}, difficulty={"max_pass_rate": 0.5})
    store = run_at(tmp_path, cfg)
    sub = Submission(store, cfg)
    monkeypatch.setattr("trajevo.data.export.trajectory", lambda attempt, *a, **k: (
        [{"messages": [{"role": "user", "content": attempt["trial"]}], "tools": []}], []))
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, **{f"solver-{i:03}": PASS for i in range(1, 4)}})
    report = await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert report["status"] == "accepted" and report["difficulty"]["verdict"] == "too_easy" and "3 of 3" in report["uncounted"]
    assert "does not count" in report["text"] and "harder" in report["text"]
    members = assignments.pool(store)["ops"]
    assert len(members) == 1 and assignments.made(store, members) == []  # a parent, not one of the run's tasks
    records, _, rejected, *_ = collect(store, cfg)  # not counted, yet every verified try is data, labelled
    assert len(records) == 3 and not rejected
    assert all(r["meta"]["counted"] is False and r["meta"]["pass_rate"] == 1.0 for r in records)


RL = config(mode="rl", harbor={"attempts": 4})


def test_rl_mode_needs_tries_that_can_land_in_its_band():
    with pytest.raises(ValueError, match="holds no pass rate"):
        config(mode="rl")  # one try passes none or all
    with pytest.raises(ValueError, match="rl_pass_rates"):
        config(difficulty={"rl_pass_rates": [0.8, 0.2]})
    with pytest.raises(ValueError, match="holds no pass rate"):
        config(mode="rl", harbor={"attempts": 2}, difficulty={"rl_pass_rates": [0.3, 0.4]})
    config(mode="rl", harbor={"attempts": 2})  # 1 of 2 is within 0.25-0.75
    for band in ([0, 0], [1, 1]):
        with pytest.raises(ValueError, match="between none and all"):
            config(mode="rl", harbor={"attempts": 4}, difficulty={"rl_pass_rates": band})


def test_the_student_role_and_its_settings_are_gone():
    for stale in ({"roles": {"student": {"model": "q"}}}, {"student": {"attempts": 4}}, {"length": {"bounds": [0.4, 0.8]}},
                  {"export": {"student": "on"}}):
        with pytest.raises(ValueError):
            config(**stale)


async def test_an_rl_run_takes_harbor_tasks_only(tmp_path, monkeypatch):
    store = run_at(tmp_path, RL)
    sub = Submission(store, RL)
    fake = Fake(monkeypatch, sub, {})
    with pytest.raises(ConfigError, match="Harbor tasks only"):
        await sub.submit("ops", workspace(store) / "tasks/clear-duplicates")
    assert fake.bought == []


@pytest.mark.parametrize("passes, verdict", [(1, "too_hard"), (2, "fits"), (3, "fits"), (5, "too_easy")])
def test_an_rl_task_counts_when_the_model_passes_it_sometimes(passes, verdict):
    summary = submit_module.difficulty([PASS] * passes + [FAIL] * (5 - passes), RL)  # 1 of 5 is below 0.25
    assert summary["verdict"] == verdict and (submit_module.uncounted(summary, RL) is None) == (verdict == "fits")


@pytest.mark.parametrize("passes, verdict", [(1, "fits"), (3, "fits"), (4, "too_easy")])
def test_an_rl_task_the_model_passes_always_never_counts_whatever_the_band(passes, verdict):
    wide = config(mode="rl", harbor={"attempts": 4}, difficulty={"rl_pass_rates": [0, 1]})
    summary = submit_module.difficulty([PASS] * passes + [FAIL] * (4 - passes), wide)
    reason = submit_module.uncounted(summary, wide)
    assert summary["verdict"] == verdict and (reason is None) == (verdict == "fits")
    if reason:
        assert "nothing to learn from" in reason


def test_an_rl_task_the_model_rarely_solves_asks_for_an_easier_one():
    summary = submit_module.difficulty([PASS, FAIL, FAIL, FAIL, FAIL], config(mode="rl", harbor={"attempts": 5}))
    text = submit_module.render("k", {"task": "t", "track": "harbor", "status": "accepted", "difficulty": summary,
                                      "uncounted": submit_module.uncounted(summary, RL), "progress": {}})
    assert "rarely solves it" in text and "easier" in text and "passed 1 of 5 tries" in text


def test_the_rl_export_lists_tasks_and_every_try(tmp_path):
    from trajevo.data.export import rl_data
    store = run_at(tmp_path, RL)
    tries = [{**PASS, "log": str(tmp_path / "missing.jsonl")}, {**FAIL, "log": str(tmp_path / "missing.jsonl")}]
    store.save_submission("ops-t-1", {"direction": "ops", "task": "t", "track": "harbor", "status": "accepted",
                                      "attempts": tries, "difficulty": submit_module.difficulty(tries, RL)})
    tasks, rollouts, issues = rl_data(store, RL, ["ops-t-1"])
    assert tasks == [{"task": "ops-t-1", "path": "tasks/ops-t-1", "direction": "ops", "track": "harbor",
                      "model": RL.role("solver").model, "tries": 2, "passed": 1, "pass_rate": 0.5}]
    assert [r["reward"] for r in rollouts] == [1, 0] and issues["missing recorded model context"] == 2


def test_an_rl_rollout_with_a_credential_in_its_context_keeps_its_reward_but_not_its_context(tmp_path, monkeypatch):
    from trajevo.data import export
    store = run_at(tmp_path, RL)
    store.save_submission("ops-t-1", {"direction": "ops", "task": "t", "track": "harbor", "status": "accepted",
                                      "attempts": [PASS, FAIL], "difficulty": submit_module.difficulty([PASS, FAIL], RL)})
    leaked = [{"messages": [{"role": "tool", "content": "sk-secret"}]}]
    monkeypatch.setattr(export, "trajectory", lambda *a, **k: (leaked, ["credential in model context"]))
    _, rollouts, issues = export.rl_data(store, RL, ["ops-t-1"])
    assert [r["segments"] for r in rollouts] == [[], []] and [r["reward"] for r in rollouts] == [1, 0]
    assert "credential in model context" in rollouts[0]["problems"]


def test_an_rl_export_holds_every_counted_task_whatever_became_of_its_trajectories(tmp_path, monkeypatch):
    from test_assignments import accept
    from trajevo.data import export
    store = run_at(tmp_path, RL)
    key = accept(store, "ops", "audit", at=1, track="harbor")
    item = store.submission(key)
    item["difficulty"] = submit_module.difficulty([PASS, FAIL, FAIL, FAIL], RL)
    store.save_submission(key, item)
    ledger.record(store, key, "submission", store.layout.submissions / f"{key}.json")
    monkeypatch.setattr(export, "trajectory", lambda *a, **k: ([], ["model recording changed after evaluation"]))
    summary = export.export_run(store, RL)
    out = store.layout.export
    assert summary["n_trajectories"] == 0 and summary["rl_tasks"] == 1  # no SFT trajectory, still an RL task
    assert (out / "tasks" / key).is_dir() and json.loads((out / "rl_tasks.jsonl").read_text(encoding="utf-8"))["task"] == key


def accepted_with_tries(store, tmp_path, task, at, tries, uncounted=None):
    """An accepted task whose model tried it len(tries) times, every verdict in the ledger."""
    from test_assignments import accept
    key = accept(store, "ops", task, at=at, uncounted=uncounted)
    item = store.submission(key)
    log = tmp_path / "solver.jsonl"
    log.write_text(json.dumps({"seq": 0, "protocol": "openai_chat", "request": {"messages": []}, "response": {}}) + "\n", encoding="utf-8")
    item["attempts"] = []
    for index, outcome in enumerate(tries):
        trial = tmp_path / f"{key}-solver-{index}"
        write_json(trial / "out/result.json", {"failed_calls": ["c1"]})
        item["attempts"].append({**outcome, "trial": str(trial), "log": str(log)})
        write_json(store.layout.evaluations / key / f"solver-{index + 1:03}.json", outcome)
        ledger.record(store, key, f"solver-{index + 1:03}", store.layout.evaluations / key / f"solver-{index + 1:03}.json")
    item["difficulty"] = submit_module.difficulty(tries, config())
    store.save_submission(key, item)
    ledger.record(store, key, "submission", store.layout.submissions / f"{key}.json")
    return key


def test_an_sft_export_holds_every_passing_try_labelled(tmp_path, monkeypatch):
    from trajevo.data import export
    store = run_at(tmp_path, THREE)
    hard = accepted_with_tries(store, tmp_path, "hard", 1, [PASS, FAIL, FAIL])
    easy = accepted_with_tries(store, tmp_path, "easy", 2, [PASS, PASS, PASS], uncounted="the model passed 3 of 3 tries")
    messages = lambda attempt, reasoning="": [
        {"role": "system", "content": "s"},
        {"role": "user", "content": attempt.get("trial")},
        {"role": "assistant", "content": None, "reasoning_content": reasoning,
         "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "error"}, {"role": "assistant", "content": "done"}]
    monkeypatch.setattr(export, "trajectory", lambda attempt, *a, **k: ([{"messages": messages(attempt), "tools": [], "kind": "main"}], []))
    summary = export.export_run(store, THREE)
    out = store.layout.export
    sft = [json.loads(line) for line in (out / "sft.jsonl").open(encoding="utf-8")]
    assert sorted((r["meta"]["task"], r["meta"]["attempt"], r["meta"]["counted"]) for r in sft) == [
        (easy, 0, False), (easy, 1, False), (easy, 2, False), (hard, 0, True)]
    assert {r["meta"]["pass_rate"] for r in sft if r["meta"]["task"] == hard} == {1 / 3}
    assert all(r["meta"]["failed_call_turns"] == [2] and r["meta"]["sizes"]["tool_calls"] == 1 for r in sft)
    assert summary["accepted_tasks"] == 1 and summary["uncounted_trajectories"] == 3 and summary["n_trajectories"] == 4
    assert summary["sizes"]["tool_calls"] == 1 and not (out / "student_sft.jsonl").exists()
    profile = summary["profile"]
    assert profile["sources"]["records"] == {"other": 4} and profile["sources"]["records_per_task"] == 2.0
    assert profile["spreads"]["tool_calls"]["bins"][:2] == [["0", 0], ["1–10", 4]] and profile["spreads"]["tokens"] is None
    assert profile["spreads"]["tool_calls"]["max"] == 1
    assert profile["spreads"]["reasoning_per_reply"]["n"] == 8  # two replies a record
    for made in store.layout.evaluations.glob("*/solver-*.record.json"):
        made.unlink()  # the same tries, judged as having reasoned more
    monkeypatch.setattr(export, "trajectory", lambda attempt, *a, **k: (
        [{"messages": messages(attempt, "x" * (900 if attempt["trial"].endswith("-0") else 100)), "tools": [], "kind": "main"}], []))
    capped = config(harness={"attempts": 3}, export={"max_reasoning_chars": 500})
    summary = export.export_run(store, capped)
    assert summary["n_trajectories"] == 2 and summary["filtered"]["reasoning longer than export.max_reasoning_chars"] == 2


def test_the_manifest_holds_the_hashes_of_what_was_written(tmp_path, monkeypatch):
    import hashlib
    from trajevo.data import export
    store = run_at(tmp_path, THREE)
    accepted_with_tries(store, tmp_path, "hard", 1, [PASS, FAIL, FAIL])
    monkeypatch.setattr(export, "trajectory", lambda attempt, *a, **k: (
        [{"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "x"},
                       {"role": "assistant", "content": "done"}], "tools": [], "kind": "main"}], []))
    out = store.layout.export
    for _ in range(2):  # the second export takes the copied files' hashes from the first
        export.export_run(store, THREE)
        files = json.loads((out / "manifest.json").read_text(encoding="utf-8"))["files"]
        for name, entry in files.items():
            data = (out / name).read_bytes()
            assert entry == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}, name
    assert "sft.jsonl" in files and any(name.startswith("tasks/") for name in files)


async def test_the_supervisor_writes_an_export_again_only_when_its_inputs_change(tmp_path, monkeypatch):
    from test_assignments import accept
    from test_supervisor import wired
    from trajevo.production import supervisor as supervisor_module
    store, cfg, sup = wired(tmp_path, monkeypatch, [{"id": "ops", "title": "Ops", "brief": "b", "count": 3}])
    written = []
    monkeypatch.setattr(supervisor_module, "export_run", lambda store_, config_, final=False: written.append(final) or
                        write_json(store_.layout.export / "summary.json", {"n": len(written)}) or {"n": len(written)})
    monkeypatch.setattr(supervisor_module, "usage_report", lambda store_: None)
    sup.export()
    sup.exported_at = 0
    sup.export()
    assert written == [False]  # nothing new: not written again
    accept(store, "ops", "another", at=3)  # a verdict recorded in the ledger
    sup.exported_at = 0
    sup.export()
    sup.export(force=True)
    assert written == [False, False, True]  # the final one checks every verdict file

def test_the_tokens_of_a_try_are_its_model_services_count(tmp_path):
    from trajevo.data.trajectory import usage_tokens
    log = tmp_path / "calls.jsonl"
    calls = [{"usage": {"prompt_tokens": 1000, "completion_tokens": 50, "completion_tokens_details": {"reasoning_tokens": 30}}},
             {"usage": {"prompt_tokens": 1400, "completion_tokens": 80, "completion_tokens_details": {"reasoning_tokens": 60}}}]
    log.write_text("".join(json.dumps({"seq": i, "ts": i, "kind": "agent", "protocol": "openai_chat", "status": 200, "response": c}) + "\n"
                           for i, c in enumerate(calls)), encoding="utf-8")
    assert usage_tokens(log) == {"context": 1480, "output": 130, "reasoning": 90}
    log.write_text(json.dumps({"seq": 0, "ts": 0, "kind": "agent", "protocol": "openai_chat", "status": 200, "response": {}}) + "\n", encoding="utf-8")
    assert usage_tokens(log) is None


def test_the_export_trusts_the_record_made_when_the_try_was_judged(tmp_path, monkeypatch):
    from trajevo.data import export
    store = run_at(tmp_path, THREE)
    key = accepted_with_tries(store, tmp_path, "kept", 1, [PASS, FAIL, FAIL])
    made = {"fingerprint": "abc", "tokens": {"context": 900, "output": 40, "reasoning": 20},
            "segments": [{"kind": "main", "tools": [], "sizes": {"tool_calls": 0},
                          "messages": [{"role": "system", "content": "s"},
                                       {"role": "user", "content": "hi"},
                                       {"role": "assistant", "content": "done"}]}]}
    write_json(export.record_path(store, key, 0), made)
    def checked(*a, **k):
        raise AssertionError("a judged try is not checked again")
    monkeypatch.setattr(export, "trajectory", checked)
    monkeypatch.setattr(export, "run_secrets", checked)
    summary = export.export_run(store, THREE)
    line = json.loads((store.layout.export / "sft.jsonl").read_text(encoding="utf-8"))
    assert summary["n_trajectories"] == 1 and line["meta"]["tokens"]["context"] == 900 and line["meta"]["trajectory_id"] == "abc"
    assert summary["profile"]["spreads"]["tokens"]["median"] == 900


def test_a_training_record_edited_after_its_verdict_is_not_exported(tmp_path):
    import hashlib
    from trajevo.data import export
    store = run_at(tmp_path, THREE)
    key = accepted_with_tries(store, tmp_path, "kept", 1, [PASS, FAIL, FAIL])
    path = export.record_path(store, key, 0)
    write_json(path, {"fingerprint": "abc", "tokens": None, "segments": [{"kind": "main", "tools": [], "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}, {"role": "assistant", "content": "done"}]}]})
    item = store.submission(key)
    item["attempts"][0]["training_record_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    store.save_submission(key, item)
    ledger.record(store, key, "submission", store.layout.submissions / f"{key}.json")
    assert export.export_run(store, THREE, final=True)["n_trajectories"] == 1
    write_json(path, {"fingerprint": "abc", "tokens": None, "segments": [{"kind": "main", "tools": [], "messages": [{"role": "user", "content": "edited"}]}]})
    summary = export.export_run(store, THREE, final=True)
    assert summary["n_trajectories"] == 0 and summary["filtered"]["training record changed after evaluation"] == 1


def asyncio_value(value):
    import asyncio
    future = asyncio.get_event_loop().create_future()
    future.set_result(value)
    return future


async def test_the_effort_a_task_asks_is_in_its_report_and_every_record(tmp_path, monkeypatch):
    from trajevo.data.export import collect
    store = run_at(tmp_path)
    task = workspace(store) / "tasks/clear-duplicates"
    settings = read_json(task / "task.json")
    write_json(task / "task.json", {**settings, "reasoning_effort": "low"})
    sub = Submission(store, config())
    monkeypatch.setattr("trajevo.data.export.trajectory", lambda attempt, *a, **k: (
        [{"messages": [{"role": "user", "content": attempt["trial"]}], "tools": []}], []))
    Fake(monkeypatch, sub, {"oracle": PASS, "nop": FAIL, "solver-001": PASS})
    report = await sub.submit("ops", task)
    assert report["status"] == "accepted" and report["reasoning_effort"] == "low" and "at reasoning effort low" in report["text"]
    records, *_ = collect(store, config())
    assert [r["meta"]["reasoning_effort"] for r in records] == ["low"]


def test_salvage_assignment_can_take_over_original_task_name(tmp_path):
    store = run_at(tmp_path)
    store.data["assignments"] = {
        "ops-a001": {"id": "ops-a001", "direction": "ops", "kind": "derive", "status": "unfinished"},
        "ops-a002": {"id": "ops-a002", "direction": "ops", "kind": "salvage", "salvage_from": "ops-a001", "status": "running"},
        "ops-a003": {"id": "ops-a003", "direction": "ops", "kind": "derive", "status": "running"},
    }
    store.save()
    sub = Submission(store, config())
    sub.own_name("ops", "rescued-task", "ops-a001")
    with pytest.raises(ConfigError, match="belongs to assignment ops-a001"):
        sub.own_name("ops", "rescued-task", "ops-a003")
    # Salvage assignment takes ownership cleanly
    sub.own_name("ops", "rescued-task", "ops-a002")
    assert read_json(store.layout.private / "names/ops/rescued-task.json")["assignment"] == "ops-a002"
