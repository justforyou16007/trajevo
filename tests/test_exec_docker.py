"""The Docker execution side (skills/exec-docker) against the fake harness, in real containers.
Skipped without docker or the skillsbench base image."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import FAKE_CLI, REPO, exec_config
from test_exec_local import make_task

from trajevo.config import ExportConfig
from trajevo.fsutil import iter_jsonl
from trajevo.generate import handoff, load_spec
from trajevo.trajectory import analyse

RUN_DOCKER = REPO / "skills" / "exec-docker" / "scripts" / "run_docker.py"


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "image", "inspect", "skillsbench-ubuntu-base:cc"], capture_output=True)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="needs docker and skillsbench-ubuntu-base:cc")

# first record whether the container can reach the internet, then run the fake harness
MCP_PROBE = ("(cat /opt/trajevo/mcp/data.json >/dev/null 2>&1 && echo READABLE || echo DENIED) > mcp_read.txt; "
             "printf '%s\\n' '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{}}' "
             "'{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\"}' "
             "| sudo -n -u mcp /usr/local/bin/trajevo-mcp db > mcp_tools.txt 2>&1; "
             "(sudo -n -u mcp /usr/bin/python3 -c 1 >/dev/null 2>&1 && echo ANY || echo LAUNCHER-ONLY) > mcp_sudo.txt; ")
HARNESS = ["sh", "-c", MCP_PROBE + "(curl -s -m 4 -o /dev/null https://pypi.org && echo ONLINE || echo OFFLINE) > net.txt; "
           "s=\"$0\"; m=\"$1\"; shift; exec python3 /opt/fake/fake_cli.py harness --settings \"$s\" "
           "--mcp-config \"$m\" \"$@\"",
           "{settings}", "{mcp_config}"]


def _config(tmp_path: Path, url: str) -> Path:
    return exec_config(tmp_path, url, harnesses={"default": {
        "endpoint": "main", "env_passthrough": ["FAKE_NO_STREAM", "FAKE_PROBE"], "timeout_s": 240,
        "argv": HARNESS, "resume_argv": [*HARNESS, "--resume", "{session_id}"]}},
        docker={"copy_in": {str(FAKE_CLI): "/opt/fake/fake_cli.py"}, "cpus": 1, "memory": "1g"})


async def _run(cfg: Path, handoff_dir: Path, out: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(RUN_DOCKER), "--config", str(cfg), "--model", "fake-model", "--run-id", "d1-a0",
        str(handoff_dir), str(out), env=_executor_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode(errors="replace")
    return json.loads(stdout.decode().strip().splitlines()[-1])


def _executor_env() -> dict[str, str]:
    """What trajevo gives the executor: the minimal environment plus executor.env_passthrough."""
    from trajevo.agent import minimal_env

    os.environ.update({"FAKE_NO_STREAM": "1", "FAKE_PROBE": "1"})
    return minimal_env(["FAKE_UPSTREAM_KEY", "FAKE_NO_STREAM", "FAKE_PROBE"])


def _leftovers(run_id_part: str) -> list[str]:
    names = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True).stdout
    nets = subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"], capture_output=True, text=True).stdout
    return [n for n in (names + nets).split() if run_id_part in n]


async def test_single_turn_offline_container(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v1", tools=True)
    marker = os.urandom(4).hex()
    (task / "Dockerfile").write_text(f"FROM ubuntu:24.04\nRUN mkdir -p /opt/extra && echo {marker} > /opt/extra/marker\n",
                                     encoding="utf-8")
    handoff(task, tmp_path / "handoff", "h1")
    out = tmp_path / "out"
    result = await _run(_config(tmp_path, url), tmp_path / "handoff", out)
    assert result["status"] == "ok" and result["done"], result
    assert result["workdir"] == "/workspace/ledger-review"
    assert (out / "workspace" / "net.txt").read_text().strip() == "OFFLINE"
    assert (out / "workspace" / "result.txt").read_text(encoding="utf-8") == "done"
    assert (out / "workspace" / "data" / "abc.csv").exists()
    assert (out / "mcp_state" / "server.py").exists()  # the MCP dir comes back for the judge
    probe = json.loads((out / "workspace" / ".fake_probe.json").read_text(encoding="utf-8"))
    assert probe["cwd"] == "/workspace/ledger-review" and probe["skills"] == ["helper"]
    # the agent starts the server only through the launcher, as the mcp user, and cannot read its data
    assert probe["mcp"]["mcpServers"]["db"] == {"command": "sudo",
                                                "args": ["-n", "-u", "mcp", "/usr/local/bin/trajevo-mcp", "db"]}
    assert (out / "workspace" / "mcp_read.txt").read_text().strip() == "DENIED"
    assert '"name": "lookup"' in (out / "workspace" / "mcp_tools.txt").read_text()
    assert (out / "workspace" / "mcp_sudo.txt").read_text().strip() == "LAUNCHER-ONLY"
    assert (out / "mcp_state" / "data.json").exists()
    assert "FAKE_UPSTREAM_KEY" not in probe["env_keys"]
    assert probe["settings"]["env"]["ANTHROPIC_BASE_URL"].startswith("http://gateway:8080/r/")
    assert {e["kind"] for e in iter_jsonl(out / "gateway.jsonl")} == {"agent"}
    report, _ = analyse(task, load_spec(task), out, ExportConfig(max_tokens=None))
    assert report["status"] == "ok" and report["clean"], report
    assert _leftovers("d1-a0") == []


async def test_multi_turn_in_container(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v2", mode="multi")
    handoff(task, tmp_path / "handoff", "h2")
    out = tmp_path / "out"
    result = await _run(_config(tmp_path, url), tmp_path / "handoff", out)
    assert result["status"] == "ok" and result["turns"] == 2 and result["done"], result
    assert (out / "workspace" / "followup_2.txt").exists()
    report, _ = analyse(task, load_spec(task), out, ExportConfig(max_tokens=None))
    assert report["clean"] and report["turns"] == 2, report


def test_check_runs_in_the_task_runtime_offline(tmp_path: Path) -> None:
    judge_dir = tmp_path / "judge"
    judge_dir.mkdir()
    (judge_dir / "Dockerfile").write_text("FROM ubuntu:24.04\nRUN echo runtime-tool > /opt/tool.txt\n", encoding="utf-8")
    script = ("import socket, pathlib\n"
              "tool = pathlib.Path('/opt/tool.txt').read_text().strip()\n"
              "try:\n    socket.create_connection(('1.1.1.1', 80), 3); net = 'ONLINE'\n"
              "except OSError:\n    net = 'OFFLINE'\n"
              "pathlib.Path('checked.txt').write_text(tool + ' ' + net)\n")
    proc = subprocess.run([sys.executable, str(RUN_DOCKER), "check", "--config", str(exec_config(tmp_path, "http://x")),
                           "--dir", str(judge_dir), "--dockerfile", str(judge_dir / "Dockerfile"), "--",
                           "python3", "-c", script], env=_executor_env(), capture_output=True, text=True, timeout=900)
    assert proc.returncode == 0, proc.stderr
    assert (judge_dir / "checked.txt").read_text() == "runtime-tool OFFLINE"


def test_solve_runs_the_reference_solution_offline(tmp_path: Path, upstream) -> None:
    """run_docker.py solve: the reference solution sees the workspace and MCP files where an
    attempt would, has no network, and its final state comes back like an attempt's."""
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v1", tools=True)
    handoff(task, tmp_path / "handoff", "d1")
    solution = tmp_path / "solution"
    solution.mkdir()
    (solution / "solve.sh").write_text(
        "set -e\nprintf done > result.txt\npwd > where.txt\n"
        "test -f \"$MCP_DIR/data.json\" && echo MCP >> where.txt\n"
        "(curl -s -m 4 -o /dev/null https://pypi.org && echo ONLINE || echo OFFLINE) >> where.txt\n"
        "echo changed > \"$MCP_DIR/state.txt\"\n", encoding="utf-8", newline="\n")
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(RUN_DOCKER), "solve", "--config", str(_config(tmp_path, url)),
                           "--solution", str(solution), str(tmp_path / "handoff"), str(out)],
                          capture_output=True, text=True, env=_executor_env(), timeout=600)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (out / "workspace" / "result.txt").read_text(encoding="utf-8") == "done"
    assert (out / "workspace" / "data" / "abc.csv").is_file()
    assert (out / "workspace" / "where.txt").read_text(encoding="utf-8").split() == ["/workspace/ledger-review",
                                                                                      "MCP", "OFFLINE"]
    assert (out / "mcp_state" / "state.txt").read_text(encoding="utf-8").strip() == "changed"
    assert not _leftovers("trajevo-solve-")
