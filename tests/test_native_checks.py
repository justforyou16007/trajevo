import json
import shutil
import sys

import pytest

from trajevo.core.config import Config, Endpoint
from trajevo.agents.deployment import Deployment
from trajevo.evaluation.harbor import Harbor
from trajevo.production.pipeline import Pipeline
from trajevo.core.state import Store

from conftest import REPO

pytestmark = pytest.mark.native_harbor


def production(tmp_path, **harbor):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, harbor=harbor)
    store = Store.create(tmp_path / "out", config, "Audit fresh invoices", 1)
    store.data["scenes"] = [{"id": "s1", "title": "Invoice audit", "prompt": "Audit fresh invoices"}]
    store.data["references"] = {"status": "not_applicable", "reason": "pure business request"}
    store.data["services"]["gateway"] = {"port": 8100}
    store.save()
    return store, config


def task_at(root):
    shutil.copytree(REPO / "examples/tasks/order-audit", root)
    return root


@pytest.mark.skipif(shutil.which("harbor") is None, reason="Harbor CLI is not installed")
async def test_harbor_lint_findings_make_the_package_invalid_without_budget(tmp_path):
    store, config = production(tmp_path)
    task = task_at(store.root / "work/s1/tasks/audit")
    assert await Harbor(store, config, None).lint(task) == []
    (task / "environment/docker-compose.yaml").write_text(
        "services:\n  main:\n    build: .\n    privileged: true\n", encoding="utf-8")
    result = await Pipeline(store, config).submit("s1", {"task": "tasks/audit"})
    assert result["status"] == "invalid" and not result["budget_counted"]
    assert "compose-privileged (environment/docker-compose.yaml" in result["error"]
    assert store.data["submissions"] == {}


async def test_harbor_lint_that_reports_no_findings_list_is_an_infrastructure_failure(tmp_path):
    store, config = production(tmp_path, command=[sys.executable, "-c", "print('lint crashed'); raise SystemExit(3)"])
    with pytest.raises(RuntimeError, match="lint crashed"):
        await Harbor(store, config, None).lint(tmp_path)


async def test_ignored_lint_rules_are_passed_to_harbor(tmp_path):
    script = "import sys, json; print(json.dumps([] if sys.argv[-3:-1] == ['--ignore', 'root-agent'] else [{'rule': 'x', 'message': 'y'}]))"
    store, config = production(tmp_path, command=[sys.executable, "-c", script], lint_ignore=["root-agent"])
    assert await Harbor(store, config, None).lint(tmp_path) == []


def fake_check(tmp_path, mode):
    """A stand-in for `harbor check` that records each paid invocation."""
    log = tmp_path / "check-calls.jsonl"
    script = tmp_path / f"harbor-{mode}.py"
    script.write_text(f'''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if args[0] == "lint":
    print("[]")
    raise SystemExit(0)
with open({str(log)!r}, "a", encoding="utf-8") as calls:
    calls.write(json.dumps({{"argv": args, "key": os.environ.get("TRAJEVO_REVIEW_KEY")}}) + "\\n")
job = Path(args[args.index("-o") + 1]) / args[args.index("--job-name") + 1]
job.mkdir(parents=True)
if {mode!r} == "crash":
    raise SystemExit(1)
checks = {{"anti_cheating_measures": {{"outcome": {"fail" if mode == "fail" else "pass"!r}, "explanation": "tests trust a file the agent writes"}},
          "typos": {{"outcome": "fail", "explanation": "minor"}}}}
result = {{"task_name": "audit", "error": "check agent timed out"}} if {mode!r} == "error" else {{"task_name": "audit", "checks": checks}}
(job / "check_report.json").write_text(json.dumps({{"results": [result]}}))
''', encoding="utf-8")
    return [sys.executable, str(script)], log


def calls_of(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


async def test_failed_review_rejects_the_revision_before_any_paid_trial(tmp_path, monkeypatch):
    command, log = fake_check(tmp_path, "fail")
    store, config = production(tmp_path, command=command, review_ignore=["typos"])
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    async def job(*args, **kwargs):
        pytest.fail("a rejected review must not buy reference or solver trials")
    monkeypatch.setattr(pipeline.harbor, "job", job)
    result = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert result["status"] == "rejected" and result["budget_counted"]
    assert result["evaluation"]["review"]["failed"] == [
        {"criterion": "anti_cheating_measures", "explanation": "tests trust a file the agent writes"}]
    assert "oracle" not in result["evaluation"] and store.used_submissions() == 1
    (call,) = calls_of(log)
    token = call["key"]
    assert token and token not in json.dumps(call["argv"]) and "ANTHROPIC_API_KEY=${TRAJEVO_REVIEW_KEY}" in call["argv"]
    assert any(arg.startswith("ANTHROPIC_BASE_URL=http://host.docker.internal:8100/r/") for arg in call["argv"])
    overlay = json.loads(call["argv"][call["argv"].index("--ek") + 1].split("=", 1)[1])
    assert "image: trajevo-runtime:24.04" in open(overlay[0], encoding="utf-8").read()
    base = json.loads(open(call["argv"][call["argv"].index("-c") + 1], encoding="utf-8").read())
    assert base == {"agent_timeout_multiplier": 1000}  # Harbor's 30-minute reviewer cap is lifted


async def test_passing_review_is_reused_without_a_second_paid_check(tmp_path):
    command, log = fake_check(tmp_path, "pass")
    store, config = production(tmp_path, command=command, review_ignore=["typos"])
    harbor = Harbor(store, config, Deployment(store, config))
    task = task_at(tmp_path / "task")
    first = await harbor.review("key", task)
    assert first["graded"] and first["passed"] and first["outcomes"]["typos"] == "fail"
    assert (await harbor.review("key", task))["passed"] and len(calls_of(log)) == 1


async def test_unscored_review_waits_for_explicit_resume_and_keeps_evidence(tmp_path):
    command, log = fake_check(tmp_path, "error")
    store, config = production(tmp_path, command=command)
    harbor = Harbor(store, config, Deployment(store, config))
    task = task_at(tmp_path / "task")
    assert (await harbor.review("key", task))["problem"] == "check agent timed out"
    assert not (await harbor.review("key", task))["graded"] and len(calls_of(log)) == 1
    harbor.retry_failed = True
    assert not (await harbor.review("key", task))["graded"] and len(calls_of(log)) == 2
    assert len(list((store.root / "private/failed-trials/key-review").iterdir())) == 1


async def test_review_without_a_report_is_never_repurchased_implicitly(tmp_path):
    command, log = fake_check(tmp_path, "crash")
    store, config = production(tmp_path, command=command)
    harbor = Harbor(store, config, Deployment(store, config))
    task = task_at(tmp_path / "task")
    for _ in range(2):
        with pytest.raises(RuntimeError, match="incomplete Harbor review"):
            await harbor.review("key", task)
    assert len(calls_of(log)) == 1


async def test_explicit_resume_never_replaces_a_review_that_is_still_running(tmp_path):
    import os
    from trajevo.core.fsutil import write_json
    command, log = fake_check(tmp_path, "pass")
    store, config = production(tmp_path, command=command, timeout_s=1)  # the wait for it is bounded
    harbor = Harbor(store, config, Deployment(store, config))
    (store.root / "evaluations/key/review").mkdir(parents=True)
    write_json(store.root / "private/jobs/key-review.pid.json", {"pid": os.getpid(), "running": True})
    harbor.retry_failed = True
    with pytest.raises(RuntimeError, match="still running"):
        await harbor.review("key", task_at(tmp_path / "task"))
    assert calls_of(log) == [] and (store.root / "evaluations/key/review").is_dir()


async def test_unreadable_review_report_is_unscored_and_recoverable_on_resume(tmp_path):
    command, log = fake_check(tmp_path, "pass")
    store, config = production(tmp_path, command=command, review_ignore=["typos"])
    harbor = Harbor(store, config, Deployment(store, config))
    report = store.root / "evaluations/key/review/check_report.json"
    report.parent.mkdir(parents=True)
    report.write_text('{"results": [', encoding="utf-8")
    task = task_at(tmp_path / "task")
    assert (await harbor.review("key", task))["problem"] == "review report is unreadable"
    harbor.retry_failed = True
    assert (await harbor.review("key", task))["passed"] and len(calls_of(log)) == 1


def test_isolation_lint_rules_cannot_be_ignored():
    with pytest.raises(ValueError, match="isolation rules"):
        Config(endpoints={"main": Endpoint(upstream="https://example.invalid")},
               harbor={"lint_ignore": ["compose-privileged", "unpinned-python-dependency"]})
    Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, harbor={"lint_ignore": ["root-agent"]})
