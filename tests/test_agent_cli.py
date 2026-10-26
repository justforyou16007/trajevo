from __future__ import annotations

import sys
from pathlib import Path

import pytest

from conftest import base_config
from trajevo.agent_cli import AgentError, AgentRunner, Invocation, render_template, run_process
from trajevo.config import CliTemplate, Config


def test_render_fills_only_known_placeholders() -> None:
    template = CliTemplate(argv=["run", "{prompt}", 'x="{cwd}"', "{not json}"], env={"K": "{model}"})
    inv = render_template(template, {"prompt": "hi", "cwd": "/w", "model": "m"})
    assert inv.argv == ("run", "hi", 'x="/w"', "{not json}")
    assert inv.env == {"K": "m"} and inv.stdin_text is None


def test_render_missing_variable_and_stdin() -> None:
    with pytest.raises(AgentError, match="model"):
        render_template(CliTemplate(argv=["{model}"]), {})
    inv = render_template(CliTemplate(argv=["cat"], stdin=True), {"prompt": "p"})
    assert inv.stdin_text == "p"


async def test_run_process_stdin_env_and_log(tmp_path: Path) -> None:
    code = "import os,sys; print(sys.stdin.read().upper(), os.environ['TV'])"
    inv = Invocation(argv=(sys.executable, "-c", code), env={"TV": "ok"}, stdin_text="hello")
    result = await run_process(inv, tmp_path, 30, tmp_path / "out.log")
    assert result.returncode == 0 and not result.timed_out
    assert "HELLO ok" in (tmp_path / "out.log").read_text()


async def test_run_process_timeout_kills(tmp_path: Path) -> None:
    inv = Invocation(argv=(sys.executable, "-c", "import time; time.sleep(30)"), env={}, stdin_text=None)
    result = await run_process(inv, tmp_path, 1, tmp_path / "out.log")
    assert result.timed_out and result.duration_s < 20


def _config(tmp_path: Path, argv: list[str], attempts: int = 2) -> Config:
    data = base_config(tmp_path, "http://x")
    data["cli_templates"]["py"] = {"teacher": {"argv": argv, "stdin": True}}
    data["roles"]["designer"] = {"cli": "py", "timeout_s": 30, "max_attempts": attempts}
    return Config.model_validate(data)


async def test_run_teacher_retries_with_problem_in_prompt(tmp_path: Path) -> None:
    # First attempt writes nothing useful; the retry prompt mentions the problem and succeeds.
    code = (
        "import sys,pathlib; p=sys.stdin.read(); "
        "pathlib.Path('out.txt').write_text('good' if 'Problem: out.txt' in p else 'bad')"
    )
    runner = AgentRunner(_config(tmp_path, [sys.executable, "-c", code]))
    out = tmp_path / "out.txt"

    def check() -> str | None:
        return None if out.exists() and out.read_text() == "good" else "out.txt must say good"

    await runner.run_teacher("designer", tmp_path, "do it", check)
    assert out.read_text() == "good"


async def test_run_teacher_gives_up(tmp_path: Path) -> None:
    runner = AgentRunner(_config(tmp_path, [sys.executable, "-c", "pass"], attempts=2))
    with pytest.raises(AgentError, match="never"):
        await runner.run_teacher("designer", tmp_path, "x", lambda: "never valid")
    assert (tmp_path / ".trajevo" / "designer.log").exists()


async def test_valid_output_accepted_even_after_timeout(tmp_path: Path) -> None:
    code = "import pathlib,time,sys; sys.stdin.read(); pathlib.Path('out.txt').write_text('ok'); time.sleep(30)"
    data = base_config(tmp_path, "http://x")
    data["cli_templates"]["py"] = {"teacher": {"argv": [sys.executable, "-c", code], "stdin": True}}
    data["roles"]["designer"] = {"cli": "py", "timeout_s": 3, "max_attempts": 2}
    runner = AgentRunner(Config.model_validate(data))
    result = await runner.run_teacher("designer", tmp_path, "x", lambda: None if (tmp_path / "out.txt").exists() else "missing")
    assert result.timed_out  # but not retried: the contract was met


async def test_unread_stdin_cannot_hang(tmp_path: Path) -> None:
    inv = Invocation(argv=(sys.executable, "-c", "import time; time.sleep(30)"), env={}, stdin_text="x" * 5_000_000)
    result = await run_process(inv, tmp_path, 2, tmp_path / "out.log")
    assert result.timed_out and result.duration_s < 20


def test_minimal_env_drops_secrets(monkeypatch) -> None:
    from trajevo.agent_cli import minimal_env

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    monkeypatch.setenv("MY_TOOL_HOME", "/opt/tool")
    env = minimal_env(["MY_TOOL_HOME"])
    assert "OPENAI_API_KEY" not in env and env["MY_TOOL_HOME"] == "/opt/tool" and "PATH" in {k.upper() for k in env}


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX-only")
async def test_background_children_are_reaped(tmp_path: Path) -> None:
    import os
    import time

    code = (
        "import subprocess,sys; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "open('child.pid','w').write(str(p.pid))"
    )
    inv = Invocation(argv=(sys.executable, "-c", code), env={}, stdin_text=None)
    result = await run_process(inv, tmp_path, 30, tmp_path / "out.log")
    assert result.returncode == 0
    pid = int((tmp_path / "child.pid").read_text())
    time.sleep(0.5)
    with pytest.raises(OSError):
        os.kill(pid, 0)
