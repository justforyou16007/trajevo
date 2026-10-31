import asyncio
import json
from pathlib import Path
import pytest
from conftest import make_config
from test_exec_local import make_task
from trajevo.fsutil import copy_tree
from trajevo.verify import read_reward, verify


def test_strict_success_is_not_a_score_threshold(tmp_path):
    p = tmp_path / "reward.json"
    p.write_text(json.dumps({"score": 0.99, "passed": False}))
    assert read_reward(tmp_path)["passed"] is False
    p.unlink()
    (tmp_path / "reward.txt").write_text("0.99")
    assert read_reward(tmp_path)["passed"] is False
    (tmp_path / "reward.txt").write_text("1")
    assert read_reward(tmp_path)["passed"] is True


def test_native_rewardkit_dimensions_and_explicit_completion(tmp_path):
    p = tmp_path / "reward.json"
    p.write_text(json.dumps({"correctness": .75, "quality": 1, "reward": .9}))
    assert read_reward(tmp_path)["ratio"] == .9
    assert not read_reward(tmp_path)["passed"]
    p.write_text(json.dumps({"partial_credit": .99, "task_completed_correctly": 0}))
    assert not read_reward(tmp_path)["passed"]
    p.write_text(json.dumps({"correctness": 1, "quality": 1}))
    assert read_reward(tmp_path)["passed"]
    (tmp_path / "reward-details.json").write_text(json.dumps({"criteria":[{"error":"upstream unavailable"}]}))
    with pytest.raises(ValueError, match="judge error"):
        read_reward(tmp_path)


@pytest.mark.parametrize("data", [{"score": float('nan'), "passed": True}, {"score": True,"passed":True},
                                 {"score": 1,"passed":"true"}, {"score":1},
                                 {"score":1,"passed":True,"checks":[{"passed":1}]}])
def test_invalid_rewards_are_unscored(tmp_path, data):
    (tmp_path / "reward.json").write_text(json.dumps(data))
    with pytest.raises(ValueError):
        read_reward(tmp_path)


async def test_authored_verifier_runs_on_private_final_state(tmp_path):
    config = make_config(tmp_path, "http://unused")
    t = make_task(tmp_path, "native-task")
    attempt = tmp_path / "attempt"
    copy_tree(t / "environment/workspace", attempt / "out/workspace")
    assert not (await verify(config, t, attempt))["passed"]
    (attempt / "out/workspace/result.txt").write_text("done")
    result = await verify(config, t, attempt)
    assert result["graded"] and result["passed"] and result["ratio"] == 1
    (t / "tests/test.sh").write_text('exit 3\n')
    result = await verify(config, t, attempt)
    assert not result["graded"]  # stale success files cannot survive a failed verification


async def test_verifier_isolation_is_required(tmp_path):
    from trajevo.config import ConfigError
    config = make_config(tmp_path, "http://unused", execution={"local_verifier":False})
    t = make_task(tmp_path, "native-task")
    with pytest.raises(ConfigError, match="runtime_command"):
        await verify(config, t, tmp_path / "attempt")
