"""Interrupting TrajEvo never kills or silently rebuys paid Harbor work."""
import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from trajevo.agents import deployment as deployment_module
from trajevo.cli import dispatch, parser, release
from trajevo.core.config import Config, Endpoint
from trajevo.agents.deployment import Deployment
from trajevo.core.fsutil import read_json, write_json
from trajevo.evaluation.harbor import Harbor
from trajevo.core.process import live_processes, process_alive, process_created, run
from trajevo.core.state import Store

CONFIG = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")})


def store_at(tmp_path, **harbor):
    config = Config(endpoints={"main": Endpoint(upstream="https://example.invalid")}, harbor=harbor)
    store = Store.create(tmp_path / "out", config, "Audit fresh invoices", 1)
    store.data["services"]["gateway"] = {"port": 8100}
    store.save()
    return store, config


def sleeper(tmp_path, seconds, marker=None):
    """A stand-in for a long Harbor command."""
    script = tmp_path / f"sleep-{seconds}.py"
    finish = f"open({str(marker)!r}, 'w').write('done')" if marker else "pass"
    script.write_text(f"import time\ntime.sleep({seconds})\n{finish}\n", encoding="utf-8")
    return [sys.executable, str(script)]


async def test_a_cancelled_wait_leaves_the_paid_command_running_to_completion(tmp_path):
    marker, pid_file = tmp_path / "finished", tmp_path / "jobs/job.pid.json"
    waiting = asyncio.create_task(run(sleeper(tmp_path, 2, marker), timeout=None, log=tmp_path / "jobs/job.log",
                                      pid_file=pid_file, detach=True))
    await asyncio.sleep(0.5)
    waiting.cancel()  # what Ctrl+C does to the evaluation task
    with pytest.raises(asyncio.CancelledError):
        await waiting
    (live,) = live_processes(tmp_path / "jobs")
    assert read_json(pid_file)["running"] and live["pid_file"] == pid_file
    for _ in range(100):
        if marker.exists():
            break
        await asyncio.sleep(0.1)
    assert marker.read_text() == "done"  # the command finished on its own
    await asyncio.sleep(0.3)
    assert live_processes(tmp_path / "jobs") == []


async def test_an_explicit_deadline_still_ends_a_detached_command(tmp_path):
    pid_file = tmp_path / "job.pid.json"
    with pytest.raises(TimeoutError):
        await run(sleeper(tmp_path, 30), timeout=0.5, log=tmp_path / "job.log", pid_file=pid_file, detach=True)
    state = read_json(pid_file)
    assert not state["running"] and not process_alive(state["pid"])


@pytest.mark.skipif(os.name != "nt", reason="creation-time identity is implemented for Windows")
def test_a_reused_pid_is_not_mistaken_for_the_recorded_command():
    created = process_created(os.getpid())
    assert process_alive(os.getpid(), created)
    assert not process_alive(os.getpid(), created - 60)  # the recorded command was an earlier process


def background_review(tmp_path, store, seconds):
    """A review an interrupted TrajEvo process left running: it writes its report when done."""
    report = store.root / "evaluations/key/review/check_report.json"
    result = {"results": [{"task_name": "audit", "checks": {"anti_cheating_measures": {"outcome": "pass", "explanation": "ok"}}}]}
    script = tmp_path / "review.py"  # it creates its output directory only when it finishes
    script.write_text(f"import json, os, time\ntime.sleep({seconds})\nos.makedirs({str(report.parent)!r})\n"
                      f"open({str(report)!r}, 'w').write({json.dumps(json.dumps(result))})\n", encoding="utf-8")
    process = subprocess.Popen([sys.executable, str(script)])
    write_json(store.root / "private/jobs/key-review.pid.json", {"pid": process.pid, "started_at": time.time(), "running": True})
    return process


async def test_a_review_left_running_is_collected_instead_of_bought_again(tmp_path):
    calls = tmp_path / "calls"
    store, config = store_at(tmp_path, command=[sys.executable, "-c", f"open({str(calls)!r}, 'a').write('bought')"])
    harbor = Harbor(store, config, Deployment(store, config))
    harbor.retry_failed = True  # even an explicit continue must not replace live paid work
    process = background_review(tmp_path, store, 1.5)
    result = await harbor.review("key", tmp_path)
    process.wait()
    assert result["graded"] and result["passed"] and not calls.exists()


async def test_a_stop_request_blocks_resumed_and_retried_launches_too(tmp_path, monkeypatch):
    store, config = store_at(tmp_path)
    harbor = Harbor(store, config, Deployment(store, config))
    (store.root / "evaluations/key/oracle").mkdir(parents=True)  # the CLI failed before any trial existed
    write_json(store.root / "private/jobs/key-oracle.pid.json", {"pid": 0, "running": False})
    (store.root / "private/stop").touch()
    async def native(argv, **kwargs):
        pytest.fail("a requested stop must not buy a resumed job")
    monkeypatch.setattr("trajevo.evaluation.harbor.run", native)
    with pytest.raises(RuntimeError, match="stop requested"):
        await harbor.job("key", tmp_path, "oracle")


async def test_regrades_are_bounded_across_restarts(tmp_path, monkeypatch):
    store, config = store_at(tmp_path, retries=1)
    harbor = Harbor(store, config, Deployment(store, config))
    ungraded = {"exception_info": {"exception_type": "VerifierTimeoutError"}}
    for job in ("solver-001", "solver-001-regrade-001"):  # the one allowed regrade already happened
        write_json(store.root / "evaluations/key" / job / "result.json", {"finished_at": "2026-11-03T00:00:01"})
        write_json(store.root / "evaluations/key" / job / "audit__Ab12Cd3/result.json", ungraded)
    async def native(argv, **kwargs):
        pytest.fail("no second automatic regrade")
    async def drained(*args, **kwargs):
        return True
    monkeypatch.setattr("trajevo.evaluation.harbor.run", native)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    assert not (await harbor.job("key", tmp_path, "solver-001"))["graded"]


def interrupted_trial(store, name="solver-001"):
    trial = store.root / "evaluations/key" / name / "audit__Ab12Cd3"
    write_json(trial / "config.json", {})
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    write_json(store.root / f"private/jobs/key-{name}.pid.json", {"pid": dead.pid, "started_at": time.time(), "running": True})
    return trial


@pytest.mark.parametrize("continuing", [False, True])
async def test_a_trial_whose_executor_died_is_retried_only_when_the_operator_continues(tmp_path, monkeypatch, continuing):
    store, config = store_at(tmp_path)
    harbor = Harbor(store, config, Deployment(store, config))
    harbor.retry_failed = continuing
    trial = interrupted_trial(store)
    bought = []

    async def native(argv, **kwargs):
        bought.append(argv)
        assert kwargs["detach"]
        job = store.root / "evaluations/key/solver-001"
        write_json(job / "result.json", {"finished_at": "2026-11-03T00:00:01", "started_at": "2026-11-03T00:00:00"})
        write_json(job / "audit__Zz99Yy8/result.json", {"verifier_result": {"rewards": {"task_completed_correctly": 1}}})
        return ""

    async def drained(*args, **kwargs):
        return True
    monkeypatch.setattr("trajevo.evaluation.harbor.run", native)
    monkeypatch.setattr("trajevo.evaluation.harbor.wait_drained", drained)
    if not continuing:
        with pytest.raises(RuntimeError, match="continuing the run retries it"):
            await harbor.job("key", tmp_path, "solver-001")
        assert bought == [] and trial.is_dir()
        return
    assert (await harbor.job("key", tmp_path, "solver-001"))["passed"]
    assert len(bought) == 1 and bought[0][-3:-1] == ["--config", str(store.root / "private/jobs/key-solver-001.json")]
    (archived,) = (store.root / "private/failed-trials/key-solver-001").iterdir()
    assert (archived / "audit__Ab12Cd3/config.json").is_file()  # the interrupted evidence is kept


class Docker:
    """Records docker calls; lists this run's containers and a killed trial's Harbor environment."""
    def __init__(self, store):
        self.store, self.calls = store, []

    async def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        run_id = self.store.data["id"]
        if argv[1] == "ps" and "label=com.docker.compose.project" in argv:
            return "audit__ab12cd3__env audit__ab12cd3__env-main-1\nother-task__zz__env other-task__zz__env-main-1\n"
        if argv[1] == "ps":
            return f"trajevo-{run_id}-s1 trajevo-{run_id}-gateway\n"
        if argv[1:3] == ["network", "ls"] and "label=com.docker.compose.project" in argv:
            return "audit__ab12cd3__env audit__ab12cd3__env_default\nother-task__zz__env other-task__zz__env_default\n"
        if argv[1:3] == ["network", "ls"]:
            return f"trajevo-{run_id}\n"
        if argv[1] == "images":
            assert "label=com.docker.compose.project" in argv  # only images Compose built
            return "audit__ab12cd3__env-main:latest\nother-task__zz__env-main:latest\n"
        return ""

    def removed(self):
        return [argv[-1] for argv in self.calls if argv[1] in ("rm", "rmi") or argv[1:3] == ["network", "rm"]]


@pytest.mark.parametrize("terminate", [False, True])
async def test_cleanup_keeps_the_gateway_for_background_evaluations_unless_told_to_end_them(tmp_path, monkeypatch, terminate):
    store, _ = store_at(tmp_path)
    interrupted_trial(store)
    process = subprocess.Popen(sleeper(tmp_path, 60))
    write_json(store.root / "private/jobs/key-oracle.pid.json", {"pid": process.pid, "started_at": time.time(), "running": True})
    docker = Docker(store)
    async def quiet(current):
        pass
    monkeypatch.setattr("trajevo.agents.host.stop_analysis", quiet)
    monkeypatch.setattr("trajevo.agents.deployment.run", docker)
    try:
        running = await deployment_module.stop(store, terminate_evaluations=terminate)
    finally:
        process.kill()
    run_id = store.data["id"]
    if terminate:
        assert running == 0 and not read_json(store.root / "private/jobs/key-oracle.pid.json")["running"]
        assert docker.removed() == [f"trajevo-{run_id}-gateway", "audit__ab12cd3__env-main-1",
                                    "audit__ab12cd3__env_default", "audit__ab12cd3__env-main:latest"]  # another task's environment stays
    else:
        assert running == 1 and docker.removed() == []
    # The author is stopped and kept, with the network it is attached to: continuing starts it again.
    assert ["docker", "stop", f"trajevo-{run_id}-s1"] in docker.calls


async def test_an_evaluation_that_cannot_be_ended_stays_tracked_with_its_gateway(tmp_path, monkeypatch):
    store, _ = store_at(tmp_path)
    process = subprocess.Popen(sleeper(tmp_path, 60))
    pid_file = store.root / "private/jobs/key-oracle.pid.json"
    write_json(pid_file, {"pid": process.pid, "running": True})
    docker = Docker(store)
    async def quiet(current):
        pass
    async def stubborn(pid, created=None, wait_s=15):
        return False  # e.g. access denied
    monkeypatch.setattr("trajevo.agents.host.stop_analysis", quiet)
    monkeypatch.setattr("trajevo.agents.deployment.run", docker)
    monkeypatch.setattr("trajevo.agents.deployment.terminate_tree", stubborn)
    try:
        with pytest.raises(RuntimeError, match="could not end Harbor process"):
            await deployment_module.stop(store, terminate_evaluations=True)
    finally:
        process.kill()
    assert read_json(pid_file)["running"] and docker.removed() == []


async def test_finishing_with_background_evaluations_says_how_to_collect_them(tmp_path, monkeypatch, capsys):
    store, _ = store_at(tmp_path)
    async def stop(current):
        return 2
    monkeypatch.setattr("trajevo.cli.stop", stop)
    await release(store)
    assert "2 Harbor evaluation(s) keep running" in capsys.readouterr().err


async def test_the_stop_command_ends_background_work_and_leaves_it_retryable(tmp_path, monkeypatch):
    store, _ = store_at(tmp_path)
    store.data["submissions"] = {"a": {"status": "evaluating"}, "b": {"status": "accepted"}}
    store.save()
    calls = []
    async def stop(current, terminate_evaluations=False):
        calls.append(terminate_evaluations)
        return 0
    monkeypatch.setattr("trajevo.agents.deployment.stop", stop)
    result = await dispatch(parser().parse_args(["stop", "--out", str(store.root)]))
    submissions = Store(store.root).data["submissions"]
    assert calls == [True] and result["status"] == "stopped"
    assert submissions["a"]["status"] == "infrastructure_error" and submissions["b"]["status"] == "accepted"
    assert Store(store.root).used_submissions() == 1  # interrupted work does not use submission budget
