"""Harbor jobs and verdicts, model recordings and their export."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from trajevo.core.config import Config, ConfigError, Endpoint, Role
from trajevo.agents.deployment import Deployment
from trajevo.data.export import trajectory
from trajevo.data.export import usage_report
from trajevo.core.fsutil import read_json, write_json, write_jsonl
from trajevo.data.gateway import response_record
from trajevo.evaluation.harbor import Harbor, read_trial, validate_task
from trajevo.core.state import Store
from trajevo.data.trajectory import build_segments
from trajevo.data.records import normalize_responses_request
from trajevo.evaluation.leakage import check_task, LeakageIndex
import hashlib

from trajevo.core.secrets import credentials


def configuration(**values):
    return Config(endpoints={"main": Endpoint(upstream="https://models.example", api_key="upstream-private-key")}, **values)


def store_at(tmp_path, target=2):
    config = configuration()
    store = Store.create(tmp_path / "out", config, "Audit fresh invoices")
    write_json(store.layout.directions, [{"id": "s1", "title": "Invoice audit", "brief": "Audit fresh invoices", "count": target}])
    write_json(store.layout.references / "scope.json", {"status": "not_applicable", "reason": "pure business request"})
    store.data["services"]["gateway"] = {"port": 8100}
    store.save()
    return store, config


def task_at(root):
    (root / "solution").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "environment").mkdir()
    # Each task is its own piece of work: the host refuses repeats.
    (root / "instruction.md").write_text(f"Audit the {root.parent.parent.name} {root.name} invoice records of {' '.join(root.parts[-4:])} and write "
                                         f"{' and '.join(f'result {root.name} part {i}' for i in range(4))}.", encoding="utf-8")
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


async def test_native_harbor_completed_job_is_not_purchased_twice(tmp_path, monkeypatch):
    from ascendc_sandbox import AgentRunResult, EpisodeResult, VerifyResult

    store, config = store_at(tmp_path)
    deployment = Deployment(store, config)
    adapter = Harbor(store, config, deployment)
    calls = []

    async def fake_run_episode(self, task_or_dir, *, session_id, work_dir, mode="agent", model=None, verifier_env=None, agent_timeout_sec=None):
        calls.append((session_id, mode, model))
        assert model is not None
        assert "upstream-private-key" not in model.api_key
        work_dir.mkdir(parents=True, exist_ok=True)
        return EpisodeResult(
            session_id=session_id,
            task_name=Path(task_or_dir).name,
            mode=mode,
            agent=AgentRunResult(mode=mode, return_code=0, artifacts_dir=work_dir / "artifacts"),
            verify=VerifyResult(graded=True, passed=True, score=1.0, rewards={"task_completed_correctly": 1.0}),
            work_dir=work_dir,
            elapsed_sec=1.2,
        )

    async def drained(*args, **kwargs):
        return True

    monkeypatch.setattr("ascendc_sandbox.KernelSandbox.run_episode", fake_run_episode)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    task = task_at(tmp_path / "task")
    assert (await adapter.job("key", task, "solver-001"))["passed"]
    assert (await adapter.job("key", task, "solver-001"))["passed"]
    assert len(calls) == 1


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


async def test_native_regrade_reuses_saved_solver_artifacts(tmp_path, monkeypatch):
    from ascendc_sandbox import AgentRunResult, EpisodeResult, VerifyResult

    store, config = store_at(tmp_path)
    adapter = Harbor(store, config, Deployment(store, config))
    episode_calls = []
    reverify_calls = []

    async def fake_run_episode(self, task_or_dir, *, session_id, work_dir, mode="agent", model=None, verifier_env=None, agent_timeout_sec=None):
        episode_calls.append(session_id)
        artifacts = work_dir / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        (artifacts / "model_new_ascendc.py").write_text("class ModelNew: pass\n", encoding="utf-8")
        return EpisodeResult(
            session_id=session_id,
            task_name=Path(task_or_dir).name,
            mode=mode,
            agent=AgentRunResult(mode=mode, return_code=0, artifacts_dir=artifacts),
            verify=VerifyResult(graded=False, passed=False, score=0.0, infra_error=True, reason="RewardFileNotFoundError"),
            work_dir=work_dir,
            elapsed_sec=2.0,
        )

    async def fake_verify(self, task, artifacts_dir, *, session_id, work_dir, verifier_env=None, existing_runtime=None, existing_workdir=None):
        reverify_calls.append((session_id, artifacts_dir))
        return VerifyResult(graded=True, passed=True, score=1.0, rewards={"reward": 1.0})

    async def drained(*args, **kwargs):
        return True

    monkeypatch.setattr("ascendc_sandbox.KernelSandbox.run_episode", fake_run_episode)
    monkeypatch.setattr("ascendc_sandbox.KernelSandbox.verify", fake_verify)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    result = await adapter.job("key", task_at(tmp_path / "task"), "solver-001")
    assert result["passed"] and len(episode_calls) == 1 and len(reverify_calls) == 1
    assert "regrade" in reverify_calls[0][0]
    await adapter.job("key", tmp_path / "task", "solver-001")
    assert len(episode_calls) == 1 and len(reverify_calls) == 1


def test_usage_report_keeps_provider_counters_and_unknown_price(tmp_path):
    store, _ = store_at(tmp_path)
    write_jsonl(store.layout.trial_calls / "a.jsonl", [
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


def test_accepted_recording_mutation_is_explicitly_rejected(tmp_path):
    _, config = store_at(tmp_path)
    log = tmp_path / "solver.jsonl"
    recording(log)
    attempt = {"log": str(log), "record_sha256": hashlib.sha256(log.read_bytes()).hexdigest()}
    assert not trajectory(attempt, config, credentials(set()))[1]
    log.write_text("")
    assert trajectory(attempt, config, credentials(set()))[1] == ["model recording changed after evaluation"]


def test_declared_persona_is_private_under_arbitrary_filename(tmp_path):
    task = task_at(tmp_path / "task")
    text = "The private customer account has confidential settlement instructions for seven invoices."
    (task / "customer-notes.md").write_text(text)
    (task / "environment/public.txt").write_text(text)
    result = check_task(task, LeakageIndex.build([], 8), configuration().leakage, ["customer-notes.md"])
    assert not result["passed"]
    assert any("customer-notes.md" in reason for reason in result["reasons"])
