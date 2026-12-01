"""Harness trials on the host side: what goes into the evaluation container, what comes back, and
which stages are kept. The container is replaced by local processes that do what launch.py does."""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from conftest import FIXTURES, config, run_at
from trajevo.agents.deployment import ASSETS, Deployment
from trajevo.core.fsutil import read_json
from trajevo.harness.container import pack, unpack
from trajevo.harness.trial import Trials, authored_failure

HARNESS = ASSETS / "harness"


def local(argv):
    return [sys.executable if part == "python3" else part for part in argv]


class LocalContainer:
    """launch.py without a container or users: the same archives in and out."""
    def __init__(self):
        self.calls, self.keys_on_disk = [], []

    async def call(self, mode, label, payload, env=None, timeout=None):
        self.calls.append(mode)
        work = Path(tempfile.mkdtemp())
        spec = None
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
            for member in archive.getmembers():
                if member.name == "spec.json":
                    spec = json.loads(archive.extractfile(member).read())
                else:
                    archive.extract(member, work, filter="data")
        self.keys_on_disk.append(any("token" in path.read_text(errors="ignore") for path in work.rglob("*") if path.is_file()))
        try:
            if mode == "trial":
                spec.update(environment_dir=str(work / "env"), task_dir=str(work / "task"),
                            out=str(work / "out"), initial_out=str(work / "out" / ".initial"))
                spec["environment"] = {**spec["environment"], **{key: local(spec["environment"][key]) for key in ("seed", "export") if spec["environment"].get(key)},
                                       "servers": [{**server, "command": local(server["command"])} for server in spec["environment"]["servers"]]}
                (work / "task").mkdir()
                if (work / "seed").exists():
                    shutil.move(work / "seed", work / "task/seed")
                done = subprocess.run([sys.executable, str(HARNESS / "runner.py"), "-"], input=json.dumps(spec).encode(), capture_output=True)
                return pack({"out": work / "out"}), done.stderr.decode()
            (work / "verdict").mkdir()
            init_dir = work / "out" / ".initial"
            run_env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(HARNESS), str(work / "provided"), str(work / "tests")]),
                       "TRAJEVO_OUT": str(work / "out"), "TRAJEVO_VERDICT": str(work / "verdict"),
                       **({"TRAJEVO_INITIAL": str(init_dir)} if init_dir.is_dir() else {}), **(env or {})}
            done = subprocess.run([sys.executable, str(work / "tests/verify.py")], env=run_env, capture_output=True)
            (work / "verifier.log").write_bytes(done.stdout + done.stderr)
            (work / "exit_code").write_text(str(done.returncode))
            return pack({"verdict": work / "verdict", "verifier.log": work / "verifier.log", "exit_code": work / "exit_code"}), ""
        finally:
            shutil.rmtree(work, ignore_errors=True)


def trials_for(tmp_path):
    store = run_at(tmp_path)
    store.data["services"] = {"gateway": {"port": 1}}
    deployment = Deployment(store, config())
    deployment.store.data["services"] = {"gateway": {"port": 1}}
    trials = Trials(store, config(), deployment)
    trials.container = LocalContainer()
    return store, trials


def environment():
    return read_json(FIXTURES / "harness/ledger-env/environment.json")


async def test_the_reference_passes_and_doing_nothing_fails_in_separate_processes(tmp_path):
    store, trials = trials_for(tmp_path)
    task, env_dir = FIXTURES / "harness/clear-duplicates", FIXTURES / "harness/ledger-env"
    settings = {"mode": "tool_calling", "system_prompt": "p"}
    oracle = await trials.trial("k", "oracle", task, env_dir, environment(), settings, "replay")
    nop = await trials.trial("k", "nop", task, env_dir, environment(), settings, "nop")
    assert oracle["graded"] and oracle["passed"] and nop["graded"] and not nop["passed"]
    assert trials.container.calls == ["trial", "verify", "trial", "verify"]
    # The verifier saw the trial's output only: the tests arrive after the run, apart from it.
    spec = read_json(store.layout.evaluations / "k/oracle.spec.json")
    assert "keys" not in spec and spec["task"]["solution"]["steps"]
    again = await trials.trial("k", "oracle", task, env_dir, environment(), settings, "replay")
    assert again == oracle and trials.container.calls == ["trial", "verify", "trial", "verify"]  # nothing bought twice


async def test_a_finished_run_is_verified_again_but_never_run_again(tmp_path, monkeypatch):
    store, trials = trials_for(tmp_path)
    task, env_dir = FIXTURES / "harness/clear-duplicates", FIXTURES / "harness/ledger-env"
    real_verify = trials.verify
    failures = iter([{"graded": False, "passed": False, "score": None, "problem": "judge down"}])

    async def flaky(directory, task_, environment_dir, label):
        try:
            return next(failures)
        except StopIteration:
            return await real_verify(directory, task_, environment_dir, label)

    monkeypatch.setattr(trials, "verify", flaky)
    first = await trials.trial("k", "oracle", task, env_dir, environment(), {"mode": "tool_calling"}, "replay")
    second = await trials.trial("k", "oracle", task, env_dir, environment(), {"mode": "tool_calling"}, "replay")
    assert not first["graded"] and second["graded"] and second["passed"]
    assert trials.container.calls.count("trial") == 1


async def test_a_verdict_waiting_only_for_its_recording_is_not_judged_again(tmp_path, monkeypatch):
    store, trials = trials_for(tmp_path)
    task, env_dir = FIXTURES / "harness/clear-duplicates", FIXTURES / "harness/ledger-env"
    drained = iter([False, True])

    async def wait_drained(base, job):
        return next(drained)

    replay = trials.spec
    monkeypatch.setattr("trajevo.harness.trial.wait_drained", wait_drained)
    monkeypatch.setattr(trials, "spec", lambda job, task_, mode, env, settings, role="solver": replay(job, task_, "replay", env, settings))
    first = await trials.trial("k", "solver-001", task, env_dir, environment(), {"mode": "tool_calling"}, "tool_calling")
    assert not first["graded"] and first["problem"] == "model recording is still in flight"
    second = await trials.trial("k", "solver-001", task, env_dir, environment(), {"mode": "tool_calling"}, "tool_calling")
    assert second["graded"] and trials.container.calls == ["trial", "verify"]


async def test_the_environment_lists_its_tools_once(tmp_path):
    store, trials = trials_for(tmp_path)
    tools = await trials.tools(FIXTURES / "harness/ledger-env", environment())
    assert {tool["name"] for tool in tools["user"]} and tools == await trials.tools(FIXTURES / "harness/ledger-env", environment())
    assert trials.container.calls == ["trial"]


def test_archives_carry_files_and_in_memory_entries(tmp_path):
    (tmp_path / "dir/sub").mkdir(parents=True)
    (tmp_path / "dir/sub/a.txt").write_text("a")
    data = pack({"spec.json": b"{}", "env": tmp_path / "dir", "missing": tmp_path / "nothing"})
    unpack(data, tmp_path / "out")
    assert (tmp_path / "out/env/sub/a.txt").read_text() == "a" and (tmp_path / "out/spec.json").read_bytes() == b"{}"


def test_a_verifier_that_crashes_in_its_own_code_fails_the_task():
    assert authored_failure('Traceback (most recent call last):\n  File "/t/verify.py"\nNameError: name x')
    assert not authored_failure("Traceback (most recent call last):\n urllib.error.HTTPError: HTTP Error 502")


async def test_a_reference_step_the_verifier_does_not_require_is_found(tmp_path):
    store, trials = trials_for(tmp_path)
    task, env_dir = tmp_path / "clear-duplicates", FIXTURES / "harness/ledger-env"
    shutil.copytree(FIXTURES / "harness/clear-duplicates", task)
    oracle = await trials.trial("k", "oracle", task, env_dir, environment(), {"mode": "tool_calling"}, "replay")
    reference = Path(oracle["trial"]) / "out"
    found = await trials.ablation(task, env_dir, environment(), {"mode": "tool_calling"}, reference, tmp_path / "a")
    # The reads change nothing and are passed over; the verifier requires both writes.
    assert found == {"steps": 4, "checked": 2, "unchecked": 0, "unrequired": []}
    verifier = task / "tests/verify.py"
    verifier.write_text(verifier.read_text(encoding="utf-8").replace("cleared and untouched and notified", "cleared and untouched"),
                        encoding="utf-8")
    found = await trials.ablation(task, env_dir, environment(), {"mode": "tool_calling"}, reference, tmp_path / "b")
    assert found["unrequired"] == [{"step": 4, "tool": "notice_send"}]



def test_a_task_asks_its_reasoning_effort_in_the_providers_own_field(tmp_path):
    import pytest
    from trajevo.core.config import ConfigError
    from trajevo.harness.package import load_task
    store, trials = trials_for(tmp_path)
    task = tmp_path / "clear-duplicates"
    shutil.copytree(FIXTURES / "harness/clear-duplicates", task)
    env_dir = FIXTURES / "harness/ledger-env"
    settings = {"mode": "tool_calling", "system_prompt": "p"}
    assert trials.spec("j", task, "tool_calling", environment(), settings)[0]["agent_model"]["extra"] == {}
    assert trials.spec("j", task, "tool_calling", environment(), {**settings, "reasoning_effort": "low"})[0]["agent_model"]["extra"] == {"reasoning_effort": "low"}
    trials.config = config(harness={"protocol": "anthropic", "reasoning_on": {"thinking": {"type": "enabled"}}})
    spec, _ = trials.spec("j", task, "tool_calling", environment(), {**settings, "reasoning_effort": "max"})
    assert spec["agent_model"]["extra"] == {"thinking": {"type": "enabled"}, "output_config": {"effort": "max"}}
    # Another model's levels, each sent as the configuration says (or as it is, with `{}`).
    other = config(harness={"efforts": {"minimal": {"reasoning": {"effort": "minimal"}}, "medium": {}}})
    trials.config = other
    assert trials.spec("j", task, "tool_calling", environment(), {**settings, "reasoning_effort": "minimal"})[0]["agent_model"]["extra"] == {"reasoning": {"effort": "minimal"}}
    assert trials.spec("j", task, "tool_calling", environment(), {**settings, "reasoning_effort": "medium"})[0]["agent_model"]["extra"] == {"reasoning_effort": "medium"}
    data = read_json(env_dir / "environment.json")
    for cfg, bad, why in ((config(), {"reasoning_effort": "medium"}, "one of low, high, max"),
                          (other, {"reasoning_effort": "max"}, "one of minimal, medium"),
                          (config(), {"reasoning_effort": "low", "reasoning": "off"}, "needs reasoning on")):
        (task / "task.json").write_text(json.dumps({"mode": "tool_calling", **bad}), encoding="utf-8")
        with pytest.raises(ConfigError, match=why):
            load_task(task, env_dir, data, cfg)
    with pytest.raises(ValueError, match="short names"):
        config(harness={"efforts": {"very high": {}}})


async def test_replay_only_exports_initial_baseline_and_reports_changed_files(tmp_path):
    store, trials = trials_for(tmp_path)
    task, env_dir = FIXTURES / "harness/clear-duplicates", FIXTURES / "harness/ledger-env"
    res = await trials.replay_only(task, env_dir, environment(), {"mode": "tool_calling"}, tmp_path / "chk")
    assert res["problems"] == [] and "ledger.json" in res["changed_files"]
    assert (tmp_path / "chk/replay/out/.initial/ledger.json").is_file()
