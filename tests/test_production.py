from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from trajevo.core.config import Config, ConfigError, Endpoint, Role
from trajevo.agents.deployment import Deployment
from trajevo.data.export import export_run, trajectory
from trajevo.data.export import usage_report
from trajevo.core.fsutil import read_json, write_json, write_jsonl
from trajevo.data.gateway import response_record
from trajevo.evaluation.harbor import Harbor, read_trial, validate_task
from trajevo.production.pipeline import Pipeline
from analysis_output import write_analysis
from trajevo.production.prepare import source_paths, validate_prepared
from trajevo.core.state import Store
from trajevo.data.trajectory import build_segments
from trajevo.data.records import normalize_responses_request
from trajevo.evaluation.leakage import check_task, LeakageIndex
import hashlib
import asyncio
import sys
from trajevo.core.process import run


def configuration(**values):
    return Config(endpoints={"main": Endpoint(upstream="https://models.example", api_key="upstream-private-key")}, **values)


def store_at(tmp_path, target=2):
    config = configuration()
    store = Store.create(tmp_path / "out", config, "Audit fresh invoices", target)
    store.data["scenes"] = [{"id": "s1", "title": "Invoice audit", "prompt": "Audit fresh invoices"}]
    store.data["references"] = {"status": "not_applicable", "reason": "pure business request"}
    store.data["services"]["gateway"] = {"port": 8100}
    store.save()
    return store, config


def task_at(root):
    (root / "solution").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "environment").mkdir()
    (root / "instruction.md").write_text("Audit the invoice records and write a result.", encoding="utf-8")
    (root / "task.toml").write_text('schema_version="1.4"\n[verifier]\nenvironment_mode="separate"\n', encoding="utf-8")
    (root / "solution/solve.sh").write_text("echo reference", encoding="utf-8")
    (root / "tests/test.sh").write_text("echo verifier", encoding="utf-8")
    return root


def recording(path, *, second_chain=False):
    def entry(seq, system, reply):
        return {"seq": seq, "ts": seq, "kind": "agent", "protocol": "openai_chat", "status": 200,
            "request": {"model": "test-model", "messages": [{"role": "system", "content": system},
                {"role": "user", "content": "Audit these fresh invoices"}],
                "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]},
            "response": {"message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}}
    entries = [entry(0, "Actual system prompt", "Audit complete")]
    if second_chain:
        entries.append(entry(1, "Independent helper system", "Cross-check complete"))
    write_jsonl(path, entries)


def test_public_config_redacts_nested_secrets_and_allows_key_rotation():
    config = configuration(roles={"solver": Role(options={"env": {"MY_API_KEY": "nested-secret"}, "max_tokens": 123})})
    serialized = json.dumps(config.public())
    assert "upstream-private-key" not in serialized and "nested-secret" not in serialized
    assert config.public()["roles"]["solver"]["options"]["max_tokens"] == 123
    rotated = config.model_copy(deep=True)
    rotated.endpoints["main"].api_key = SecretStr("new-key")
    assert rotated.fingerprint() == config.fingerprint()


def test_host_user_and_container_solver_get_reachable_gateway_addresses(tmp_path):
    store, config = store_at(tmp_path)
    deployment = Deployment(store, config)
    assert deployment.model_env("user", "user-job")["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1:")
    assert deployment.model_env("solver", "solver-job")["ANTHROPIC_BASE_URL"].startswith("http://host.docker.internal:")
    assert deployment.model_env("author", "author-job", inside=True)["ANTHROPIC_BASE_URL"].startswith("http://gateway:")


async def test_author_container_mount_points_exist_before_docker_can_create_them_as_root(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    deployment, launched = Deployment(store, config), []
    async def docker(argv, **kwargs):
        if argv[1] == "run":
            # Docker would create a missing mount point root-owned and lock the author out of .trajevo.
            launched.append((store.root / "work/s1/.trajevo/host").is_dir())
            assert f"source={store.root / 'outbox/s1'},target=/workspace/.trajevo/host,readonly" in " ".join(argv)
        return ""
    async def owned(name):
        return {"State": {"Running": True}, "Image": "sha256:x", "NetworkSettings": {"Ports": {"6767/tcp": [{"HostPort": "16102"}]}}} if launched else None
    async def ready(url):
        pass
    monkeypatch.setattr("trajevo.agents.deployment.run", docker)
    monkeypatch.setattr(deployment, "owned", owned)
    monkeypatch.setattr(deployment, "ready", ready)
    await deployment.author("s1")
    assert launched == [True]


def test_snapshot_is_content_addressed_and_interaction_mode_is_part_of_identity(tmp_path):
    store, _ = store_at(tmp_path)
    source = task_at(store.root / "work/s1/tasks/audit")
    key, snapshot = store.snapshot(source, "s1", "audit")
    assert store.snapshot(source, "s1", "audit")[0] == key
    assert store.snapshot(source, "s1", "audit", {"simulated_user": True})[0] != key
    (source / "instruction.md").write_text("A different business task", encoding="utf-8")
    assert "different" not in (snapshot / "instruction.md").read_text()
    assert store.snapshot(source, "s1", "audit")[0] != key
    with pytest.raises(ConfigError):
        store.task("s1", "../../../outside")


def test_partial_reward_and_judge_error_are_distinct_from_success(tmp_path):
    trial = tmp_path / "trial"
    write_json(trial / "result.json", {"verifier_result": {"rewards": {"partial_credit": 0.75, "task_completed_correctly": 0}}})
    result = read_trial(trial)
    assert result["graded"] and not result["passed"] and result["score"] == 0.75
    write_json(trial / "verifier/reward-details.json", {"criteria": [{"score": 0, "error": "judge timed out"}]})
    assert not read_trial(trial)["graded"]
    (trial / "verifier/reward-details.json").unlink()
    write_json(trial / "result.json", {"exception_info": {"exception_type": "AgentAuthenticationError"}})
    assert not read_trial(trial)["graded"]


def test_artifact_collection_failure_cannot_be_accepted(tmp_path):
    trial = tmp_path / "trial"
    write_json(trial / "result.json", {"verifier_result": {"rewards": {"reward": 1}}})
    write_json(trial / "artifacts/manifest.json", [{"source": "/app/result", "status": "failed"}])
    assert not read_trial(trial)["graded"]


def test_native_task_rejects_host_mount_escape(tmp_path):
    task = task_at(tmp_path / "task")
    file = task / "environment/docker-compose.yaml"
    file.write_text('services:\n  main:\n    volumes: ["/host-secret:/data"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="host paths"):
        validate_task(task, configuration())
    file.write_text('volumes:\n  data:\n    driver_opts: {device: /}\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="external host data"):
        validate_task(task, configuration())


def test_target_counts_complete_trials_not_training_segments(tmp_path):
    store, config = store_at(tmp_path, target=1)
    task = task_at(store.root / "tasks/example")
    log = store.root / "private/records/solver.jsonl"
    recording(log, second_chain=True)
    store.data["submissions"]["example"] = {"scene": "s1", "snapshot": str(task), "evaluation": {
        "accepted": True, "attempts": [{"graded": True, "passed": True, "log": str(log)}]}}
    first = export_run(store, config)
    assert first["n_trajectories"] == 1 and first["sft_records"] == 2 and first["target_reached"]
    content = (store.root / "export/sft.jsonl").read_bytes()
    assert export_run(store, config) == first
    assert (store.root / "export/sft.jsonl").read_bytes() == content


def test_original_material_failure_cannot_be_declared_not_applicable(tmp_path):
    write_analysis(tmp_path, references={"status": "not_applicable", "reason": "download failed", "failed_sources": ["source"]})
    with pytest.raises(ConfigError, match="could not be prepared"):
        validate_prepared(tmp_path)


def test_prompt_references_accept_spaces_and_mixed_business_text(tmp_path):
    folder = tmp_path / "case notes"
    folder.mkdir()
    assert source_paths('Review orders using "case notes"', tmp_path) == [folder]
    assert source_paths("Design original procurement tasks", tmp_path) == []
    (tmp_path / "runs").mkdir()
    assert source_paths("The host runs evaluations", tmp_path) == []
    assert source_paths('Inspect "runs"', tmp_path) == [tmp_path / "runs"]


async def test_native_harbor_completed_job_is_not_purchased_twice(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    deployment = Deployment(store, config)
    adapter = Harbor(store, config, deployment)
    calls = []

    async def native(argv, **kwargs):
        calls.append(argv)
        payload = read_json(Path(argv[argv.index("--config") + 1]))
        assert "upstream-private-key" not in json.dumps(payload)
        job = Path(payload["jobs_dir"]) / payload["job_name"]
        write_json(job / "result.json", {"finished_at": "done"})
        write_json(job / "trial/result.json", {"verifier_result": {"rewards": {"task_completed_correctly": 1}}})
        return ""

    async def drained(*args, **kwargs):
        return True

    monkeypatch.setattr("trajevo.evaluation.harbor.run", native)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    task = task_at(tmp_path / "task")
    assert (await adapter.job("key", task, "solver-001"))["passed"]
    assert (await adapter.job("key", task, "solver-001"))["passed"]
    assert len(calls) == 1


async def test_identical_submissions_reuse_evidence_even_before_target_is_met(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=2)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    calls = []

    async def evaluate(key, task, **kwargs):
        calls.append(key)
        log = store.root / "private/records" / f"{key}.jsonl"
        recording(log)
        return {"accepted": True, "oracle": {"graded": True, "passed": True},
                "nop": {"graded": True, "passed": False}, "attempts": [{"graded": True, "passed": True, "log": str(log)}]}

    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    first = await pipeline.submit("s1", {"task": "tasks/audit"})
    second = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert len(calls) == 1 and first["task"] == second["task"]
    assert second["remaining_trajectories"] == 1


async def test_author_reads_redacted_solver_transcripts_of_failed_attempts(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=1)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)

    async def evaluate(key, task, **kwargs):
        log = store.root / "private/records" / f"{key}.jsonl"
        recording(log)
        text = log.read_text(encoding="utf-8").replace("Audit complete", "Tried key upstream-private-key, then gave up")
        log.write_text(text, encoding="utf-8")
        return {"accepted": False, "review": {"graded": True, "passed": True, "failed": []},
                "oracle": {"graded": True, "passed": True}, "nop": {"graded": True, "passed": False},
                "attempts": [{"graded": True, "passed": False, "log": str(log)}, {"graded": True, "passed": False, "score": 0}]}

    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    first = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert first["status"] == "rejected" and first["evaluation"]["review"]["passed"]
    attempts = first["evaluation"]["attempts"]
    assert attempts[0]["transcript"] == f".trajevo/host/rollouts/{first['task']}/solver-001.md" and "transcript" not in attempts[1]
    written = store.root / "outbox/s1/rollouts" / first["task"] / "solver-001.md"  # host-owned, read-only to the author
    text = written.read_text(encoding="utf-8")
    assert "gave up" in text and "Audit these fresh invoices" in text
    assert "upstream-private-key" not in text and "[redacted]" in text
    modified = written.stat().st_mtime_ns
    cached = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert cached["evaluation"]["attempts"][0]["transcript"] == attempts[0]["transcript"]
    assert written.stat().st_mtime_ns == modified


async def test_links_planted_in_the_workspace_cannot_redirect_host_output(tmp_path, monkeypatch):
    import os
    store, config = store_at(tmp_path, target=1)
    task_at(store.root / "work/s1/tasks/audit")
    outside = store.root / "private/planted"
    outside.mkdir(parents=True)
    trajevo = store.root / "work/s1/.trajevo"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(trajevo))  # junctions need no symlink privilege
    else:
        os.symlink(outside, trajevo, target_is_directory=True)
    pipeline = Pipeline(store, config)
    async def evaluate(key, task, **kwargs):
        log = store.root / "private/records" / f"{key}.jsonl"
        recording(log)
        return {"accepted": False, "review": {"graded": True, "passed": True, "failed": []},
                "oracle": {"graded": True, "passed": True}, "nop": {"graded": True, "passed": False},
                "attempts": [{"graded": True, "passed": False, "log": str(log)}]}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    report = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert report["status"] == "rejected" and report["evaluation"]["attempts"][0]["transcript"].startswith(".trajevo/host/")
    assert list(outside.iterdir()) == [] and (store.root / "outbox/s1/rollouts").is_dir()


async def test_attempt_without_a_completed_model_call_reports_no_empty_transcript(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=1)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    async def evaluate(key, task, **kwargs):
        log = store.root / "private/records" / f"{key}.jsonl"
        write_jsonl(log, [{"seq": 0, "ts": 0, "kind": "agent", "protocol": "anthropic", "status": 502, "error": "bad gateway",
                           "request": {"model": "m", "messages": [{"role": "user", "content": "Audit"}]}}])
        return {"accepted": False, "review": {"graded": True, "passed": True, "failed": []},
                "oracle": {"graded": True, "passed": True}, "nop": {"graded": True, "passed": False},
                "attempts": [{"graded": True, "passed": False, "log": str(log)}]}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    attempt = (await pipeline.submit("s1", {"task": "tasks/audit"}))["evaluation"]["attempts"][0]
    assert "transcript" not in attempt and "no completed model call" in attempt["transcript_error"]
    assert not (store.root / "outbox/s1/rollouts").exists()


async def test_unwritable_transcript_destination_keeps_the_verdict(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=1)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    async def evaluate(key, task, **kwargs):
        log = store.root / "private/records" / f"{key}.jsonl"
        recording(log)
        (store.root / "outbox/s1/rollouts" / key / "solver-001.md").mkdir(parents=True)
        return {"accepted": False, "review": {"graded": True, "passed": True, "failed": []},
                "oracle": {"graded": True, "passed": True}, "nop": {"graded": True, "passed": False},
                "attempts": [{"graded": True, "passed": False, "log": str(log)}]}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    result = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert result["status"] == "rejected" and result["evaluation"]["attempts"][0]["transcript_error"]


def test_responses_recording_keeps_tool_calls_and_restores_linked_history(tmp_path):
    tool = {"type": "function", "name": "read_file", "parameters": {"type": "object"}}
    output = [{"type": "function_call", "call_id": "c1", "name": "read_file", "arguments": "{}"}]
    response = response_record("openai_responses", False, json.dumps({"id": "r1", "status": "completed", "output": output}))
    assert response["message"]["tool_calls"][0]["id"] == "c1"
    log = tmp_path / "responses.jsonl"
    write_jsonl(log, [
        {"seq": 0, "ts": 0, "protocol": "openai_responses", "status": 200,
         "request": {"model": "model", "instructions": "System", "input": "Read the file", "tools": [tool]}, "response": response},
        {"seq": 1, "ts": 1, "protocol": "openai_responses", "status": 200,
         "request": {"model": "model", "instructions": "System", "previous_response_id": "r1",
                     "input": [{"type": "function_call_output", "call_id": "c1", "output": "contents"}], "tools": [tool]},
         "response": {"message": {"role": "assistant", "content": "Done"}, "finish_reason": "stop"}},
    ])
    segments = build_segments(log, [])
    assert len(segments) == 1
    assert [m["role"] for m in segments[0].messages] == ["system", "user", "assistant", "tool", "assistant"]


async def test_vacuous_nop_pass_blocks_paid_solver(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    adapter = Harbor(store, config, Deployment(store, config))
    calls = []
    async def job(key, task, name, **kwargs):
        calls.append(name)
        return {"graded": True, "passed": True, "score": 1}
    monkeypatch.setattr(adapter, "job", job)
    result = await adapter.evaluate("key", tmp_path)
    assert not result["accepted"] and result["attempts"] == []
    assert calls == ["oracle", "nop"]


async def test_native_regrade_reuses_saved_solver_artifacts(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    adapter = Harbor(store, config, Deployment(store, config))
    calls = []
    async def native(argv, **kwargs):
        payload = read_json(Path(argv[argv.index("--config") + 1]))
        calls.append(payload)
        job = Path(payload["jobs_dir"]) / payload["job_name"]
        write_json(job / "result.json", {"finished_at": "done"})
        result = ({"exception_info": {"exception_type": "RewardFileNotFoundError"}} if len(calls) == 1 else
                  {"verifier_result": {"rewards": {"reward": 1}}})
        write_json(job / "trial/result.json", result)
        return ""
    async def drained(*args, **kwargs):
        return True
    monkeypatch.setattr("trajevo.evaluation.harbor.run", native)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    result = await adapter.job("key", task_at(tmp_path / "task"), "solver-001")
    assert result["passed"] and len(calls) == 2
    assert calls[1]["source_jobs"][0]["action"] == "regrade"
    assert calls[1]["source_jobs"][0]["path"].endswith("solver-001")
    await adapter.job("key", tmp_path / "task", "solver-001")
    assert len(calls) == 2


def test_usage_report_keeps_provider_counters_and_unknown_price(tmp_path):
    store, _ = store_at(tmp_path)
    write_jsonl(store.root / "private/records/a.jsonl", [
        {"endpoint": "author", "status": 200, "response": {"usage": {"input_tokens": 11, "output_tokens": 3}}},
        {"endpoint": "author", "status": 502, "response": {"usage": None}},
        {"endpoint": "solver", "status": 200, "response": {"usage": {"input_tokens": 7}}},
    ])
    report = usage_report(store)
    assert report["cost_usd"] is None
    assert report["roles"]["author"]["usage"]["input_tokens"] == 11
    assert report["roles"]["author"]["errors"] == 1
    assert report["roles"]["author"]["calls_without_usage"] == 1


def test_responses_namespace_tool_schemas_are_not_lost():
    _, tools = normalize_responses_request({"tools": [
        {"type": "namespace", "name": "helpers", "tools": [{"type": "function", "name": "lookup", "strict": True,
         "parameters": {"type": "object", "properties": {"sku": {"type": "string"}}}}]},
        {"type": "web_search"}]})
    assert tools[0]["function"]["name"] == "helpers.lookup" and tools[0]["function"]["strict"]
    assert tools[1] == {"type": "web_search"}


def test_short_original_text_is_not_checkable(tmp_path):
    write_analysis(tmp_path, references={"status": "ready", "reason": "source extracted"})
    root = tmp_path / "references/texts"
    root.mkdir(parents=True)
    (root / "short.txt").write_text("tiny source")
    with pytest.raises(ConfigError, match="extracted task texts"):
        validate_prepared(tmp_path)


def test_accepted_recording_mutation_is_explicitly_rejected(tmp_path):
    _, config = store_at(tmp_path)
    log = tmp_path / "solver.jsonl"
    recording(log)
    attempt = {"log": str(log), "record_sha256": hashlib.sha256(log.read_bytes()).hexdigest()}
    assert not trajectory(attempt, config, [])[1]
    log.write_text("")
    assert trajectory(attempt, config, [])[1] == ["model recording changed after evaluation"]


def test_declared_persona_is_private_under_arbitrary_filename(tmp_path):
    task = task_at(tmp_path / "task")
    text = "The private customer account has confidential settlement instructions for seven invoices."
    (task / "customer-notes.md").write_text(text)
    (task / "environment/public.txt").write_text(text)
    result = check_task(task, LeakageIndex.build([], 8), configuration().leakage, ["customer-notes.md"])
    assert not result["passed"]
    assert any("customer-notes.md" in reason for reason in result["reasons"])


async def test_concurrent_submissions_cannot_overrun_revision_budget(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=5)
    config.budget.submissions = 1
    config.harbor.concurrency = 3
    for name in ("one", "two", "three"):
        task_at(store.root / "work/s1/tasks" / name)
    pipeline = Pipeline(store, config)
    calls = []
    async def evaluate(key, task, **kwargs):
        calls.append(key)
        await asyncio.sleep(0.01)
        return {"accepted": False, "attempts": [], "oracle": {"graded": True, "passed": False},
                "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    results = await asyncio.gather(*(pipeline.submit("s1", {"task": "tasks/" + name}) for name in ("one", "two", "three")))
    assert len(calls) == 1 and len(store.data["submissions"]) == 1
    assert sum(bool(result.get("budget_exhausted")) for result in results) == 2


async def test_author_receives_native_root_cause_without_credentials(tmp_path):
    store, config = store_at(tmp_path)
    with pytest.raises(RuntimeError) as caught:
        await run([sys.executable, "-c", "print('network policy unsupported; upstream-private-key'); raise SystemExit(1)"],
                  log=tmp_path / "native.log")
    detail = Pipeline(store, config).diagnostics(caught.value)
    assert "network policy unsupported" in detail and "upstream-private-key" not in detail


async def test_invalid_package_and_invalid_queue_json_do_not_consume_submission_budget(tmp_path):
    store, config = store_at(tmp_path)
    pipeline = Pipeline(store, config)
    task = store.root / "work/s1/tasks/invalid"
    task.mkdir(parents=True)
    result = await pipeline.submit("s1", {"task": "tasks/invalid"})
    assert result["status"] == "invalid" and not result["budget_counted"]
    broken = store.root / "work/s1/.trajevo/requests/broken.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{bad json")
    assert (await pipeline.submit_file("s1", broken))["status"] == "invalid"
    assert store.used_submissions() == 0 and store.data["submissions"] == {}


async def test_identical_concurrent_submission_and_cached_result_at_budget_limit(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=5)
    config.budget.submissions = 1
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    calls = []
    async def evaluate(*args, **kwargs):
        calls.append(args[0])
        await asyncio.sleep(.01)
        return {"accepted": False, "attempts": [], "oracle": {"graded": True, "passed": False},
                "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    results = await asyncio.gather(*(pipeline.submit("s1", {"task": "tasks/audit"}) for _ in range(3)))
    assert len(calls) == 1 and store.used_submissions() == 1
    assert all(item["status"] == "rejected" for item in results)
    assert all(item["task"] == results[0]["task"] for item in results)


async def test_infrastructure_error_waits_for_explicit_resume_without_consuming_budget(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    calls = []
    async def evaluate(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 1:
            raise RuntimeError("gateway unavailable: upstream-private-key")
        return {"accepted": False, "attempts": [], "oracle": {"graded": True, "passed": False},
                "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    first = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert first["status"] == "infrastructure_error" and first["retryable"] and not first["budget_counted"]
    assert "upstream-private-key" not in json.dumps(first) and store.used_submissions() == 0
    assert (await pipeline.submit("s1", {"task": "tasks/audit"}))["status"] == "infrastructure_error"
    assert len(calls) == 1
    pipeline = Pipeline(store, config)  # a new operator-initiated resume
    pipeline.harbor.retry_failed = True
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    assert (await pipeline.submit("s1", {"task": "tasks/audit"}))["status"] == "rejected"
    assert len(calls) == 2 and store.used_submissions() == 1


async def test_ungraded_native_result_is_infrastructure_error(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    async def evaluate(*args, **kwargs):
        return {"accepted": False, "attempts": [], "oracle": {"graded": False, "passed": False},
                "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    report = await pipeline.submit("s1", {"task": "tasks/audit"})
    assert report["status"] == "infrastructure_error" and store.used_submissions() == 0


async def test_a_task_may_be_revised_a_limited_number_of_times(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, target=5)
    config.budget.revisions_per_task = 2
    task = task_at(store.root / "work/s1/tasks/audit")
    pipeline = Pipeline(store, config)
    calls = []
    async def evaluate(key, *args, **kwargs):
        calls.append(key)
        if len(calls) == 2:
            raise RuntimeError("gateway unavailable")  # unscored: it uses no revision
        return {"accepted": False, "attempts": [], "oracle": {"graded": True, "passed": False}, "nop": {"graded": True, "passed": False}}
    monkeypatch.setattr(pipeline.harbor, "evaluate", evaluate)
    reports = []
    for version in range(5):
        (task / "instruction.md").write_text(f"Audit the invoice records, version {version}.", encoding="utf-8")
        reports.append(await pipeline.submit("s1", {"task": "tasks/audit"}))
    assert [r["status"] for r in reports] == ["rejected", "infrastructure_error", "rejected", "rejected", "revision_limit"]
    assert [r.get("revisions_left") for r in reports[:4]] == [2, 2, 1, 0]
    assert len(calls) == 4 and "design a new, independent task" in reports[-1]["error"] and not reports[-1]["budget_counted"]
    other = task_at(store.root / "work/s1/tasks/other")  # another task starts with all its revisions
    assert (await pipeline.submit("s1", {"task": "tasks/other"}))["status"] == "rejected" and other.is_dir()
    assert config.budget.submissions is None and not pipeline._out_of_submissions()  # no overall cap by default


def test_the_solver_compacts_at_the_export_limit_and_long_runs_are_kept(tmp_path):
    from trajevo.data.export import trajectory
    store, config = store_at(tmp_path)
    harbor = Pipeline(store, config).harbor
    agent, _ = harbor.agent("solver", "job")
    assert agent["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == str(config.export.max_tokens)
    config.roles["solver"] = config.role("solver").model_copy(update={"options": {"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000"}}})
    assert harbor.agent("solver", "job")[0]["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "150000"  # an explicit setting wins
    recording(tmp_path / "solver.jsonl")
    config.export.max_tokens = 10  # far below the recording's bytes: without a tokenizer nothing is guessed
    segments, problems = trajectory({"log": str(tmp_path / "solver.jsonl")}, config, [])
    assert segments and problems == []
