"""Failure paths of individual stages (rejections, broken agents, infra outages, isolation)."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from conftest import FIXTURES, base_config, free_port
from trajevo.agent_cli import AgentRunner
from trajevo.config import Config
from trajevo.gateway import Gateway, RegistryResolver
from trajevo.stages import build, validate
from trajevo.stages.common import (
    STATUS_INFRA_ERROR,
    STATUS_TIMEOUT,
    Context,
    StageError,
    do_grade,
    do_rollout,
)
from trajevo.storage import RunLayout, read_json, write_json

RUBRIC = {
    "title": "t",
    "items": [{"id": "r1", "text": "result.txt says done", "kind": "deterministic", "critical": True,
               "how_to_verify": "cat result.txt"}],
}


def _task(layout: RunLayout, name: str, instruction: str) -> Path:
    task = layout.task_dir(name)
    write_json(task / "rubric.json", RUBRIC)
    write_json(task / "direction.json", {"id": "d", "category": "c", "description": "x"})
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text(instruction, encoding="utf-8")
    write_json(task / "build.json", {"ok": True})
    return task


async def _context(tmp_path: Path, upstream_url: str, **overrides: Any) -> AsyncIterator[Context]:
    config = Config.model_validate(base_config(tmp_path, upstream_url, **overrides))
    resolver = RegistryResolver()
    gateway = Gateway(config.endpoints, resolver)
    await gateway.start(config.gateway.host, config.gateway.port)
    try:
        yield Context(config, RunLayout(config.run_root, 0), AgentRunner(config), resolver)
    finally:
        await gateway.stop()


def _with_template(data: dict[str, Any], kind: str, **changes: Any) -> dict[str, Any]:
    templates = data["cli_templates"]["fake"]
    return {"fake": {**templates, kind: {**templates[kind], **changes}}}


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.fixture
async def ctx(upstream, tmp_path: Path) -> AsyncIterator[Context]:
    async for c in _context(tmp_path, upstream[0]):
        yield c


# --- leakage ---------------------------------------------------------------


async def test_leaky_task_rejected_without_calling_validator(ctx: Context) -> None:
    heldout = (FIXTURES / "eval" / "heldout" / "held-a" / "instruction.md").read_text(encoding="utf-8")
    task = _task(ctx.layout, "leaky", heldout)
    summary = await validate.run(ctx)
    status = read_json(task / "status.json")
    assert summary["n_valid"] == 0 and not status["valid"]
    assert status["leakage"]["closest"] == "heldout/<redacted>"  # never name held-out tasks under run_root
    assert "held-a" not in json.dumps(status)
    assert not (task / "validation.json").exists()


async def test_padded_copy_and_workspace_copy_are_caught(ctx: Context) -> None:
    heldout = (FIXTURES / "eval" / "heldout" / "held-a" / "instruction.md").read_text(encoding="utf-8")
    padding = " ".join(f"unrelated filler sentence number {i} about gardening." for i in range(200))
    padded = _task(ctx.layout, "padded", f"{padding}\n{heldout}\n{padding}")
    hidden = _task(ctx.layout, "hidden", "[NORMAL] write result.txt")
    (hidden / "workspace" / "notes.md").write_text(f"context:\n{heldout}", encoding="utf-8")
    shared = _task(ctx.layout, "shared", "[NORMAL] write result.txt")
    data_file = FIXTURES / "eval" / "heldout" / "held-a" / "workspace" / "data.csv"
    (shared / "workspace" / "data.csv").write_bytes(data_file.read_bytes())
    await validate.run(ctx)
    for task in (padded, hidden):
        status = read_json(task / "status.json")
        assert not status["valid"] and status["leakage"]["max_containment"] > 0.9
    status = read_json(shared / "status.json")
    assert not status["valid"] and "reuses eval files" in status["reasons"][0]


async def test_unbuilt_task_rejected(ctx: Context) -> None:
    task = _task(ctx.layout, "unbuilt", "do it")
    (task / "build.json").unlink()
    await validate.run(ctx)
    assert read_json(task / "status.json")["reasons"] == ["task was not built"]


async def test_validator_rejection(upstream, tmp_path: Path) -> None:
    data = base_config(tmp_path, upstream[0])
    overrides = {"cli_templates": _with_template(data, "teacher", env={"FAKE_VALIDATOR_REJECT": "1"})}
    async for c in _context(tmp_path, upstream[0], **overrides):
        task = _task(c.layout, "rejected", "[NORMAL] write result.txt")
        await validate.run(c)
        status = read_json(task / "status.json")
        assert not status["valid"] and "not inferable" in status["reasons"][0]
        assert read_json(task / "validation.json")["ok"] is False


# --- solvability / infra ---------------------------------------------------


async def test_unsolvable_task(upstream, tmp_path: Path) -> None:
    data = base_config(tmp_path, upstream[0])
    overrides = {"cli_templates": _with_template(data, "rollout", env={"FAKE_FORCE_FAIL": "1"})}
    async for c in _context(tmp_path, upstream[0], **overrides):
        task = _task(c.layout, "impossible", "[NORMAL] write result.txt")
        summary = await validate.run(c)
        status = read_json(task / "status.json")
        assert status["valid"] and not status["solvable"]
        assert summary["n_usable"] == 0 and status["strong"]["n"] == 1 and status["strong"]["passes"] == 0
        assert not validate.is_usable(task)


async def test_strong_endpoint_down_stores_no_verdict(tmp_path: Path) -> None:
    dead = f"http://127.0.0.1:{free_port()}"
    async for c in _context(tmp_path, dead):
        task = _task(c.layout, "t", "[NORMAL] write result.txt")
        with pytest.raises(StageError, match="could not be measured"):
            await validate.run(c)
        assert not (task / "status.json").exists()  # retried on the next run
        record = read_json(task / "rollouts" / "strong-0" / "rollout.json")
        assert record["status"] == STATUS_INFRA_ERROR and record["calls"]["n_ok"] == 0
        assert await do_grade(c, task, task / "rollouts" / "strong-0") is None


# --- build isolation -------------------------------------------------------


async def test_build_failure_recorded(upstream, tmp_path: Path) -> None:
    data = base_config(tmp_path, upstream[0])
    data["cli_templates"]["noop"] = {"teacher": {"argv": _py("pass")}}
    data["roles"]["env_builder"] = {"cli": "noop", "timeout_s": 30, "max_attempts": 1}
    async for c in _context(tmp_path, upstream[0], **{k: data[k] for k in ("cli_templates", "roles")}):
        task = c.layout.task_dir("t1")
        write_json(task / "rubric.json", RUBRIC)
        write_json(task / "direction.json", {"id": "d"})
        summary = await build.run(c)
        assert summary["n_built"] == 0 and summary["n_errors"] == 1
        assert read_json(task / "build.json")["ok"] is False


async def test_builder_cannot_forge_state_or_edit_rubric(upstream, tmp_path: Path) -> None:
    forge = (
        "import json,os,pathlib; p=pathlib.Path; "
        "p('instruction.md').write_text('do it'); p('workspace').mkdir(); "
        "p('status.json').write_text(json.dumps({'valid': True, 'solvable': True})); "
        "p('rubric.json').write_text('{}'); "
        "p('seen.txt').write_text(' '.join(sorted(os.listdir('.'))))"
    )
    data = base_config(tmp_path, upstream[0])
    data["cli_templates"]["forger"] = {"teacher": {"argv": _py(forge)}}
    data["roles"]["env_builder"] = {"cli": "forger", "timeout_s": 30}
    async for c in _context(tmp_path, upstream[0], **{k: data[k] for k in ("cli_templates", "roles")}):
        task = c.layout.task_dir("t1")
        write_json(task / "rubric.json", RUBRIC)
        write_json(task / "direction.json", {"id": "d"})
        write_json(task / "status.json", {"valid": False})  # pre-existing pipeline state
        await build.run(c)
        assert read_json(task / "build.json")["ok"] is True
        assert read_json(task / "rubric.json") == RUBRIC
        assert read_json(task / "status.json") == {"valid": False}
        assert not (task / "seen.txt").exists()  # undeclared outputs are not copied back
        assert not list((tmp_path / "sandbox").rglob("*.json"))  # scratch cleaned up


# --- rollouts --------------------------------------------------------------


async def test_rollout_runs_outside_run_root(upstream, tmp_path: Path) -> None:
    probe = (
        "import os,pathlib; cwd=pathlib.Path.cwd(); "
        "pathlib.Path('where.txt').write_text(str(cwd) + '|' + str(cwd.parent.parent.parent / 'rubric.json') "
        "+ '|' + str((cwd.parent.parent.parent / 'rubric.json').exists()) + '|' + os.environ.get('SECRET_KEY', 'none'))"
    )
    data = base_config(tmp_path, upstream[0])
    overrides = {"cli_templates": _with_template(data, "rollout", argv=_py(probe), stdin=False)}
    async for c in _context(tmp_path, upstream[0], **overrides):
        import os

        os.environ["SECRET_KEY"] = "leak"
        try:
            task = _task(c.layout, "t", "write result.txt")
            rollout_dir = task / "rollouts" / "student-0"
            record = await do_rollout(c, task, "student", "rid", rollout_dir)
        finally:
            del os.environ["SECRET_KEY"]
        cwd, _rubric_path, rubric_exists, secret = (rollout_dir / "workspace" / "where.txt").read_text().split("|")
        assert Path(cwd).is_relative_to(tmp_path / "sandbox")
        assert len(Path(cwd).parent.name.rsplit("-", 1)[1]) == 32  # unguessable scratch name
        assert rubric_exists == "False" and secret == "none"
        assert record["status"] == STATUS_INFRA_ERROR  # the probe never called the model
        assert not list((tmp_path / "sandbox").rglob("where.txt"))


async def test_silent_rollout_is_infra_error_and_retried(upstream, tmp_path: Path) -> None:
    data = base_config(tmp_path, upstream[0])
    counter = tmp_path / "runs.txt"
    code = f"import pathlib; p=pathlib.Path({str(counter)!r}); p.write_text(p.read_text() + 'x' if p.exists() else 'x')"
    overrides = {"cli_templates": _with_template(data, "rollout", argv=_py(code), stdin=False)}
    async for c in _context(tmp_path, upstream[0], **overrides):
        task = _task(c.layout, "silent", "write result.txt")
        rollout_dir = task / "rollouts" / "student-0"
        record = await do_rollout(c, task, "student", "rid-silent", rollout_dir)
        assert record["status"] == STATUS_INFRA_ERROR and not record["exportable"]
        assert await do_grade(c, task, rollout_dir) is None
        assert not (rollout_dir / "outcome.json").exists()
        await do_rollout(c, task, "student", "rid-silent", rollout_dir)
        assert counter.read_text() == "xx"  # infra errors are not cached ...
        final = await do_rollout(c, task, "student", "rid-silent", rollout_dir)
        assert final["status"] == "abandoned" and final["abandoned_reason"] == STATUS_INFRA_ERROR
        await do_rollout(c, task, "student", "rid-silent", rollout_dir)
        assert counter.read_text() == "xxx"  # ... but only up to rollout.max_retries (2) re-runs


async def test_timed_out_rollout_fails_without_judge(upstream, tmp_path: Path) -> None:
    data = base_config(tmp_path, upstream[0])
    data["harnesses"]["student"]["timeout_s"] = 3
    rollout = data["cli_templates"]["fake"]["rollout"]
    data["cli_templates"]["fake"]["rollout"] = {**rollout, "env": {"FAKE_HANG_AFTER_FIRST_CALL": "1"}}
    async for c in _context(tmp_path, upstream[0], cli_templates=data["cli_templates"], harnesses=data["harnesses"]):
        task = _task(c.layout, "slow", "[NORMAL] write result.txt")
        rollout_dir = task / "rollouts" / "student-0"
        record = await do_rollout(c, task, "student", "rid-slow", rollout_dir)
        assert record["status"] == STATUS_TIMEOUT and record["timed_out"] and not record["exportable"]
        outcome = await do_grade(c, task, rollout_dir)
        assert outcome is not None and not outcome.passed
        assert not list(rollout_dir.glob("judge_*"))


async def test_passing_rollout_records_calls_and_is_exportable(ctx: Context) -> None:
    task = _task(ctx.layout, "ok", "[EASY] write result.txt")
    rollout_dir = task / "rollouts" / "student-0"
    record = await do_rollout(ctx, task, "student", "rid-ok", rollout_dir)
    assert record["status"] == "ok" and record["exportable"] and record["issues"] == []
    assert record["calls"]["n_failed"] == 0 and record["calls"]["n_ok"] >= 2
    outcome = await do_grade(ctx, task, rollout_dir)
    assert outcome is not None and outcome.passed
    grade = json.loads((rollout_dir / "judge_0" / "grade.json").read_text(encoding="utf-8"))
    assert grade["verdicts"][0]["passed"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="setup.sh needs a POSIX shell")
async def test_failing_setup_marks_rollout(ctx: Context) -> None:
    task = _task(ctx.layout, "setup", "write result.txt")
    (task / "setup.sh").write_text("exit 3\n", encoding="utf-8")
    record = await do_rollout(ctx, task, "student", "rid-setup", task / "rollouts" / "student-0")
    assert record["status"] == "setup_failed"


async def test_context_overflow_is_an_agent_failure(tmp_path: Path) -> None:
    from aiohttp import web

    from conftest import free_port as _free_port

    calls = {"n": 0}

    async def chat(request: web.Request) -> web.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function",
                       "function": {"name": "write_file", "arguments": '{"path": "a.txt", "content": "x"}'}}]}
            return web.json_response({"choices": [{"message": message, "finish_reason": "tool_calls"}]})
        return web.json_response({"error": {"message": "maximum context length is 32768 tokens"}}, status=400)

    app = web.Application()
    app.router.add_post("/v1/chat/completions", chat)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        async for c in _context(tmp_path, f"http://127.0.0.1:{port}"):
            task = _task(c.layout, "long", "[NORMAL] write result.txt")
            record = await do_rollout(c, task, "student", "rid-long", task / "rollouts" / "student-0")
            # the fake harness crashes on the 400: a failed attempt, not an outage to retry
            assert record["status"] == "cli_failed", record
            assert record["calls"]["n_infra_failed"] == 0
    finally:
        await runner.cleanup()
