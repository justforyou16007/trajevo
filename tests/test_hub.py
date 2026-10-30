"""``trajevo data`` against fakes: a direction session (fake_cli ``direction``) writes Harbor
tasks, checks and calibrates them through ``trajevo-env``; the hub runs the reference
solutions, untouched workspaces and solver attempts (exec-local), grades them and exports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FIXTURES, RUN_PY, make_config

from trajevo.calibrate import ACCEPTED, NOP_NONZERO, ORACLE_FAILED, TOO_EASY, TOO_HARD, verdict
from trajevo.directions import direction_problems, parse_directions, select
from trajevo.fsutil import iter_jsonl, read_json
from trajevo.harbor import export_task, layout_problems, stage, tomllib
from trajevo.hub import Hub

FEEDBACK = """# Feedback

## 4. 环境方向

### 方向 1：账本核对（真实账本）

正文。

| 字段 | 内容 |
|---|---|
| 交互 | 单轮 |
| 是否带 skills | 是。测评题都带方法 skill |
| 是否带 MCP | 否 |
| 数据 | csv |
| 运行环境 | python3 |

### 方向 2（低优先级）：客服对话

| 字段 | 内容 |
|---|---|
| 交互 | 多轮。模拟用户是来电客户 |
| 是否带 skills | 否 |
| 是否带 MCP | 是，后台工具 |
| 数据 | json |

## 5. 上一轮的教训

不属于任何方向。
"""


def test_directions_are_parsed_from_feedback() -> None:
    directions = parse_directions(FEEDBACK)
    assert [d.id for d in directions] == ["d01", "d02"]
    one, two = directions
    assert (one.title, one.mode, one.with_skills, one.with_mcp, one.data) == ("账本核对（真实账本）", "single", True,
                                                                               False, "csv")
    assert (two.title, two.mode, two.with_skills, two.with_mcp) == ("客服对话", "multi", False, True)
    assert "上一轮的教训" not in two.text and "正文" in one.text
    assert direction_problems(directions) == []
    assert [d.id for d in select(directions, ["2"])] == ["d02"]
    with pytest.raises(ValueError, match="unknown directions"):
        select(directions, ["d07"])
    vague = parse_directions("### 方向 1：x\n\n| 交互 | 看情况 |\n| 是否带 skills | 是 |\n")
    assert "交互" in direction_problems(vague)[0] and "是否带 MCP" in direction_problems(vague)[0]


def test_verdicts(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url)
    assert verdict(config, 1.0, 0.0, [1.0, 0.2, 1.0, 0.2], [True, False, True, False])[0] == ACCEPTED
    assert verdict(config, 1.0, 0.0, [1.0] * 4, [True] * 4)[0] == TOO_EASY
    assert verdict(config, 1.0, 0.0, [0.2] * 4, [False] * 4)[0] == TOO_HARD
    assert verdict(config, 0.5, 0.0, [1.0] * 4, [True] * 4)[0] == ORACLE_FAILED
    assert verdict(config, 1.0, 0.2, [1.0] * 4, [True] * 4)[0] == NOP_NONZERO
    mean = config.model_copy(update={"calibrate": config.calibrate.model_copy(update={"metric": "mean_ratio"})})
    assert verdict(mean, 1.0, 0.0, [0.5, 0.5, 0.5, 0.5], [False] * 4)[0] == TOO_HARD  # no spread
    assert verdict(mean, 1.0, 0.0, [0.3, 0.7, 0.4, 0.6], [False] * 4)[0] == ACCEPTED


def _harbor_task(root: Path) -> Path:
    (root / "environment" / "workspace").mkdir(parents=True)
    (root / "environment" / "workspace" / "a.csv").write_text("x,y\n", encoding="utf-8")
    (root / "environment" / "mcp").mkdir()
    (root / "environment" / "mcp" / "servers.json").write_text(json.dumps({"mcpServers": {"books": {
        "command": "python3", "args": ["{mcp_dir}/s.py", "--root", "{workdir}"]}}}), encoding="utf-8")
    (root / "solution").mkdir()
    (root / "solution" / "solve.sh").write_text("true\n", encoding="utf-8")
    (root / "solution" / "transcript.md").write_text("notes\n", encoding="utf-8")
    (root / "task.toml").write_text('[task]\nname = "t/x"\n\n[metadata]\nmode = "single"\nworkdir_name = "books"\n\n'
                                    '[[metadata.data_sources]]\nfile = "workspace/a.csv"\nmaterial = "m/a.csv"\n'
                                    'use = "as_is"\nsource = "https://example.org"\n', encoding="utf-8")
    (root / "instruction.md").write_text("Do it.\n", encoding="utf-8")
    (root / "rubric.json").write_text(json.dumps({"items": [{"id": "r1", "criterion": "c"}]}), encoding="utf-8")
    return root


def test_harbor_layout_stage_and_export(tmp_path: Path) -> None:
    task = _harbor_task(tmp_path / "books-task")
    assert layout_problems(task) == []
    staged = stage(task, tmp_path / "staged", "books-task")
    spec = read_json(staged / "task.json")
    assert spec["id"] == "books-task" and spec["workdir_name"] == "books" and spec["data_sources"][0]["material"]
    assert (staged / "workspace" / "a.csv").is_file() and (staged / "mcp" / "servers.json").is_file()
    assert (staged / "solution" / "solve.sh").is_file()
    out = export_task(task, staged, tmp_path / "export" / "d01-books-task")
    toml = tomllib.loads((out / "task.toml").read_text(encoding="utf-8"))
    assert toml["environment"]["network_mode"] == "no-network" and toml["environment"]["workdir"] == "/workspace/books"
    assert toml["environment"]["mcp_servers"][0]["args"] == ["/opt/trajevo/mcp/s.py", "--root", "/workspace/books"]
    dockerfile = (out / "environment" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY workspace/ /workspace/books/" in dockerfile and dockerfile.startswith("FROM ubuntu:24.04")
    assert not (out / "rubric.json").exists() and not (out / "solution" / "transcript.md").exists()
    assert "https://example.org" in (out / "DATA_SOURCES.md").read_text(encoding="utf-8")
    # the rubric becomes a Reward Kit judge: numeric 0..max_score, weighted by max_score
    assert "rewardkit /tests" in (out / "tests" / "test.sh").read_text(encoding="utf-8")
    judge = tomllib.loads((out / "tests" / "rubric.toml").read_text(encoding="utf-8"))
    assert judge["judge"]["cwd"] == "/workspace/books" and judge["scoring"]["aggregation"] == "weighted-mean"
    assert [(c["id"], c["type"], c["max"], c["weight"]) for c in judge["criterion"]] == [("r1", "numeric", 5.0, 5.0)]
    # layout problems the author is told about
    (task / "notes.txt").write_text("x", encoding="utf-8")
    (task / "environment" / "data.csv").write_text("x", encoding="utf-8")
    (task / "solution" / "solve.sh").unlink()
    problems = layout_problems(task)
    assert len(problems) == 3 and "solve.sh" in problems[2]
    assert "lowercase" in layout_problems(task, "Bad_Name")[0]


async def test_data_end_to_end(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    feedback = tmp_path / "feedback.md"
    feedback.write_text(FEEDBACK, encoding="utf-8")
    solve = ["{python}", str(RUN_PY), "solve", "--config", str(tmp_path / "exec.yaml"), "--solution", "{solution}",
             "{handoff}", "{out}"]
    config = make_config(tmp_path, url, feedback=str(feedback),
                         executor={"solve_command": solve},
                         hub={"tasks_per_direction": 2, "max_rounds": 1, "session_restarts": 0, "local_session": True},
                         calibrate={"attempts": 4, "low": 0.25, "high": 0.75})
    result = await Hub(config, 3, only=["1"]).run()
    root = config.run_root / "iter-003"
    work = root / "directions" / "d01"
    assert result["ended"]["d01"]["tasks"] == {"easy-ledger": "rejected", "flaky-ledger": ACCEPTED,
                                               "free-ledger": "rejected"}, (work / "work" / "session.log").read_text(
        encoding="utf-8")
    state = read_json(work / "state.json")["tasks"]
    assert [r["verdict"] for r in state["flaky-ledger"]["rounds"]] == [ACCEPTED]
    assert [r["verdict"] for r in state["easy-ledger"]["rounds"]] == [TOO_EASY, TOO_EASY]
    # the free item made the untouched workspace score; after removing it, the task is too easy
    assert [r["verdict"] for r in state["free-ledger"]["rounds"]] == [NOP_NONZERO, TOO_EASY]
    assert state["flaky-ledger"]["rounds"][0]["materials"][0]["ok"]

    report = read_json(work / "rounds" / "flaky-ledger" / "r0" / "cal" / "calibration.json")
    assert report["oracle"]["ratio"] == 1.0 and report["nop"]["ratio"] == 0.0 and report["pass_rate"] == 0.5
    assert [a["passed"] for a in report["attempts"]] == [True, False, True, False]
    # the author's report sits in the session's work dir; the rubric-free details do not leak
    md = (work / "work" / "reports" / "flaky-ledger" / "r0.md").read_text(encoding="utf-8")
    assert "accepted" in md and "a1.transcript.md" in md
    assert (work / "work" / "reports" / "flaky-ledger" / "r0" / "a0.transcript.md").is_file()
    # the session saw only its work dir; calibration ran on a snapshot
    assert not (work / "work" / "rounds").exists()
    assert (work / "rounds" / "flaky-ledger" / "r0" / "snapshot" / "task.toml").is_file()

    # the session ran to its end (status with Chinese titles printed as UTF-8)
    sessions = read_json(work / "session" / "sessions.json")
    assert sessions[0]["returncode"] == 0, (work / "session").glob("*.stderr.log")
    assert '"title": "账本核对（真实账本）"' in (work / "work" / "session.log").read_text(encoding="utf-8")

    export = root / "export"
    sft = list(iter_jsonl(export / "sft.jsonl"))
    assert sft and {r["meta"]["task_id"] for r in sft} == {"d01-flaky-ledger"}
    assert {r["meta"]["attempt"] for r in sft} == {"a0", "a2"}  # passed and clean only
    assert all(r["meta"]["direction"] == "d01" and r["meta"]["verdict"] == ACCEPTED for r in sft)
    rollouts = list(iter_jsonl(export / "rollouts.jsonl"))
    by_task = {}
    for r in rollouts:
        by_task.setdefault(r["meta"]["task"], []).append(r)
    assert len(by_task["flaky-ledger"]) == 4 and len(by_task["easy-ledger"]) == 8
    assert {r["meta"]["passed"] for r in by_task["flaky-ledger"]} == {True, False}
    assert (export / "tasks" / "d01-flaky-ledger" / "task.toml").is_file()
    assert not (export / "tasks" / "d01-easy-ledger").exists()
    summary = read_json(export / "summary.json")
    assert summary["n_accepted"] == 1 and summary["n_tasks"] == 3 and summary["verdicts"][TOO_EASY] == 2
    stats = read_json(export / "stats.json")
    assert stats["directions"][0]["n_accepted"] == 1
    flaky = next(t for t in stats["tasks"] if t["task"] == "flaky-ledger")
    assert flaky["real_files"] == ["workspace/data/q3.csv"] and flaky["oracle"] == 1.0

    # resuming: nothing runs again
    before = (work / "rounds" / "flaky-ledger" / "r0" / "cal" / "calibration.json").stat().st_mtime_ns
    again = await Hub(make_config(tmp_path, url, feedback=str(feedback), executor={"solve_command": solve},
                                  hub={"tasks_per_direction": 1, "local_session": True}), 3, only=["1"]).run()
    assert again["ended"]["d01"]["accepted"] == 1
    assert (work / "rounds" / "flaky-ledger" / "r0" / "cal" / "calibration.json").stat().st_mtime_ns == before


async def test_data_refuses_bad_inputs(tmp_path: Path, upstream) -> None:
    from trajevo.config import ConfigError

    url, _ = upstream
    feedback = tmp_path / "feedback.md"
    feedback.write_text(FEEDBACK, encoding="utf-8")
    config = make_config(tmp_path, url, feedback=str(feedback))
    with pytest.raises(ConfigError, match="solve_command"):
        await Hub(config, 1).run()
    with pytest.raises(ConfigError, match="local_session"):
        await Hub(make_config(tmp_path, url, feedback=str(feedback), executor={"solve_command": ["x"]}), 1).run()
    bad = tmp_path / "bad.md"
    bad.write_text("### 方向 1：x\n\n| 交互 | 看情况 |\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="does not state"):
        await Hub(make_config(tmp_path, url, feedback=str(bad), executor={"solve_command": ["x"]},
                              hub={"local_session": True}), 1).run()
    bench = (FIXTURES / "task_texts" / "bench-001.txt").read_text(encoding="utf-8")
    leaky = tmp_path / "leaky.md"
    leaky.write_text(FEEDBACK + "\n" + bench, encoding="utf-8")
    with pytest.raises(ConfigError, match="too similar"):
        Hub(make_config(tmp_path, url, feedback=str(leaky)), 1).directions()


def test_export_always_verifies_with_the_rubric(tmp_path: Path) -> None:
    """An authored tests/test.sh never replaces the calibrated rubric: it moves to tests/checks/."""
    task = _harbor_task(tmp_path / "books-task")
    (task / "tests").mkdir()
    (task / "tests" / "test.sh").write_text("exit 0\n", encoding="utf-8")
    staged = stage(task, tmp_path / "staged", "books-task")
    out = export_task(task, staged, tmp_path / "out")
    assert "rewardkit /tests" in (out / "tests" / "test.sh").read_text(encoding="utf-8")
    assert (out / "tests" / "rubric.toml").is_file()
    assert (out / "tests" / "checks" / "test.sh").read_text(encoding="utf-8") == "exit 0\n"


async def test_incomplete_rounds_give_no_verdict_and_jobs_survive_a_restart(tmp_path: Path, upstream) -> None:
    """Attempts that could not run (here: the executor always fails) never produce a verdict
    from the remaining ones, and the round is not used up; finished jobs answer after a restart;
    a report path the author replaced by a link is not written through."""
    import asyncio

    from trajevo.calibrate import Calibrator, Limits
    from trajevo.directions import parse_directions
    from trajevo.judging import Agents
    from trajevo.leakage import index_for
    from trajevo.service import DirectionLayout, DirectionService

    url, _ = upstream
    solve = ["{python}", str(RUN_PY), "solve", "--config", str(tmp_path / "exec.yaml"), "--solution", "{solution}",
             "{handoff}", "{out}"]
    config = make_config(tmp_path, url, executor={"solve_command": solve, "command": ["{python}", "-c", "raise SystemExit(3)"]},
                         pipeline={"infra_retries": 0})
    direction = parse_directions(FEEDBACK)[0]
    lay = DirectionLayout(tmp_path / "d01")

    def service() -> DirectionService:
        limits = Limits(asyncio.Semaphore(2), asyncio.Semaphore(2), asyncio.Semaphore(2))
        return DirectionService(config, direction, lay, Calibrator(config, Agents(config, tmp_path / "logs"), limits),
                                lambda: index_for(config.leakage, FIXTURES / "task_texts"))

    (lay.materials / "ledgers").mkdir(parents=True)
    (lay.materials / "ledgers" / "q3.csv").write_text("account,amount\n4000,12.50\n", encoding="utf-8")
    (lay.materials / "manifest.jsonl").write_text(json.dumps({"file": "ledgers/q3.csv", "kind": "data", "format": "csv"})
                                                  + "\n", encoding="utf-8")
    task = lay.tasks / "flaky-ledger"
    (task / "environment" / "workspace" / "data").mkdir(parents=True)
    (task / "environment" / "workspace" / "data" / "q3.csv").write_bytes((lay.materials / "ledgers" / "q3.csv").read_bytes())
    (task / "environment" / "skills" / "ledger").mkdir(parents=True)
    (task / "environment" / "skills" / "ledger" / "SKILL.md").write_text("---\nname: ledger\n---\n", encoding="utf-8")
    (task / "solution").mkdir()
    (task / "solution" / "solve.sh").write_text("printf done > result.txt\n", encoding="utf-8", newline="\n")
    (task / "task.toml").write_text('[metadata]\nmode = "single"\nworkdir_name = "books"\n\n[[metadata.data_sources]]\n'
                                    'file = "workspace/data/q3.csv"\nmaterial = "ledgers/q3.csv"\nuse = "as_is"\n',
                                    encoding="utf-8")
    (task / "instruction.md").write_text("[FLAKY] Create result.txt with the word that means finished.\n", encoding="utf-8")
    (task / "rubric.json").write_text(json.dumps({"items": [{"id": "r1", "criterion": "done", "max_score": 4},
                                                            {"id": "r2", "criterion": "says", "max_score": 1}]}),
                                      encoding="utf-8")
    first = service()
    started = await first.calibrate("flaky-ledger")
    await first.wait_idle()
    job = first.job(started["job"])
    assert job["state"] == "failed" and "not used up" in job["why"] and "could not be run" in job["why"], job
    assert first.state["tasks"]["flaky-ledger"]["rounds"] == []  # the round is free again

    # a finished round answers `wait` after a restart
    first.state["tasks"]["flaky-ledger"]["rounds"] = [{"round": 0, "job": "flaky-ledger-r0-abc", "verdict": "too_easy",
                                                       "why": "w"}]
    first._save()
    second = service()
    second.resume()
    assert second.job("flaky-ledger-r0-abc")["verdict"] == "too_easy"

    # a link in reports/ is removed, never followed
    outside = tmp_path / "outside"
    outside.mkdir()
    lay.reports.mkdir(parents=True, exist_ok=True)
    _dir_link(outside, lay.reports / "flaky-ledger")
    (lay.round("flaky-ledger", 0) / "staged").mkdir(parents=True, exist_ok=True)
    second._author_report("flaky-ledger", 0, {"verdict": "too_easy", "why": "w", "oracle": {}, "nop": {}, "attempts": []})
    assert list(outside.iterdir()) == [] and (lay.reports / "flaky-ledger" / "r0.md").is_file()
    # a linked task is refused
    _dir_link(task, lay.tasks / "linked-task")
    assert "is not a directory" in str(await _error(second.check("linked-task")))


def _dir_link(target: Path, link: Path) -> None:
    """A directory link: a symlink, or on Windows without the privilege a junction."""
    import os
    import subprocess
    import sys

    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if sys.platform != "win32":
            pytest.skip("cannot create directory links here")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


async def _error(aw) -> Exception | None:
    try:
        await aw
    except ValueError as exc:
        return exc
    return None
