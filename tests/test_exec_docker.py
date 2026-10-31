"""The Docker execution side (skills/exec-docker) against the fake harness, in real containers.
Skipped without docker or the prepared approved runtime image."""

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
from trajevo.tasks import handoff, load_spec
from trajevo.trajectory import analyse

RUN_DOCKER = REPO / "skills" / "exec-docker" / "scripts" / "run_docker.py"


def _docker_ready() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "image", "inspect", "trajevo-runtime:24.04"], capture_output=True)
    return probe.returncode == 0


pytestmark = pytest.mark.skipif(not _docker_ready(), reason="needs docker and trajevo-runtime:24.04")

# first record whether the container can reach the internet, then run the fake harness
MCP_PROBE = ("(cat /opt/trajevo/mcp/data.json >/dev/null 2>&1 && echo READABLE || echo DENIED) > mcp_read.txt; "
             "printf '%s\\n' '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"initialize\",\"params\":{}}' "
             "'{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/list\"}' "
             "| sudo -n -u mcp /usr/local/bin/trajevo-mcp db > mcp_tools.txt 2>&1; "
             "(sudo -n -u mcp /usr/bin/python3 -c 1 >/dev/null 2>&1 && echo ANY || echo LAUNCHER-ONLY) > mcp_sudo.txt; ")
HARNESS = ["sh", "-c", MCP_PROBE + "(curl -s -m 4 -o /dev/null https://pypi.org && echo ONLINE || echo OFFLINE) > net.txt; "
           "exec python3 /opt/fake/fake_cli.py harness \"$@\"", "fake-harness"]


def _config(tmp_path: Path, url: str) -> Path:
    return exec_config(tmp_path, url, harnesses={"default": {
        "endpoint": "main", "env_passthrough": ["FAKE_NO_STREAM", "FAKE_PROBE"], "timeout_s": 240,
        "command": HARNESS}},
        docker={"copy_in": {str(FAKE_CLI): "/opt/fake/fake_cli.py"}, "cpus": 1, "memory": "1g"},
        env={"cpus": 1, "memory": "1500m"})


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
    (task / "environment/seed.txt").write_text(marker)
    (task / "environment/Dockerfile").write_text("FROM trajevo-runtime:24.04\nCOPY seed.txt /opt/extra/marker\n",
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
    probe = json.loads((out / 'workspace/.fake_probe.json').read_text())
    assert probe['mcp'] is None and '--mcp-config' not in probe['argv']
    assert '--resume' in probe['argv'] and '--strict-mcp-config' in probe['argv']
    report, _ = analyse(task, load_spec(task), out, ExportConfig(max_tokens=None))
    assert report["clean"] and report["turns"] == 2, report


def test_check_runs_in_the_task_runtime_offline(tmp_path: Path) -> None:
    judge_dir = tmp_path / "judge"
    judge_dir.mkdir()
    (judge_dir / "Dockerfile").write_text("FROM trajevo-runtime:24.04\nRUN echo runtime-tool > /opt/tool.txt\n", encoding="utf-8")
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
    (task / "environment/seed.txt").write_text("public seed")
    (task / "environment/Dockerfile").write_text("FROM trajevo-runtime:24.04\nCOPY seed.txt /opt/seed.txt\n")
    handoff(task, tmp_path / "handoff", "d1")
    solution = tmp_path / "solution"
    solution.mkdir()
    (solution / "solve.sh").write_text(
        "set -e\nprintf done > result.txt\npwd > where.txt\ncat /opt/seed.txt > copied-seed.txt\n"
        "test -f \"$MCP_DIR/data.json\" && echo MCP >> where.txt\n"
        "(curl -s -m 4 -o /dev/null https://pypi.org && echo ONLINE || echo OFFLINE) >> where.txt\n"
        "echo changed > \"$MCP_DIR/state.txt\"\n", encoding="utf-8", newline="\n")
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(RUN_DOCKER), "solve", "--config", str(_config(tmp_path, url)),
                           "--solution", str(solution), str(tmp_path / "handoff"), str(out)],
                          capture_output=True, text=True, env=_executor_env(), timeout=600)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert (out / "workspace" / "result.txt").read_text(encoding="utf-8") == "done"
    assert (out / "workspace/copied-seed.txt").read_text() == "public seed"
    assert (out / "workspace" / "data" / "abc.csv").is_file()
    assert (out / "workspace" / "where.txt").read_text(encoding="utf-8").split() == ["/workspace/ledger-review",
                                                                                      "MCP", "OFFLINE"]
    assert (out / "mcp_state" / "state.txt").read_text(encoding="utf-8").strip() == "changed"
    assert not _leftovers("trajevo-solve-")


async def test_native_verifier_checks_final_state_and_exports_unchanged(tmp_path, upstream):
    from conftest import make_config
    from trajevo.verify import verify
    from trajevo.harbor import export_task
    from trajevo.fsutil import copy_tree

    url, _ = upstream
    task = make_task(tmp_path / "tasks", "native-copy")
    (task / "environment/seed.txt").write_text("public asset", encoding="utf-8")
    (task / "environment/Dockerfile").write_text(
        "FROM trajevo-runtime:24.04\nCOPY seed.txt /opt/input.txt\n", encoding="utf-8")
    original = (task / "tests/test.sh").read_bytes()
    cfgpath = _config(tmp_path, url)
    config = make_config(tmp_path, url, execution={"local_verifier": False, "runtime_command": [
        "{python}", str(RUN_DOCKER), "check", "--config", str(cfgpath), "--dir", "{dir}",
        "--dockerfile", "{dockerfile}"]})
    attempt = tmp_path / "attempt"
    copy_tree(task / "environment/workspace", attempt / "out/workspace")
    (attempt / "out/workspace/result.txt").write_text("done")
    result = await verify(config, task, attempt)
    assert result.get("graded") and result.get("passed"), result
    exported = export_task(task, tmp_path / "export")
    assert (exported / "tests/test.sh").read_bytes() == original


async def test_hub_with_real_rewardkit_and_docker(tmp_path, upstream, monkeypatch):
    from conftest import make_config
    from test_hub import FEEDBACK
    from trajevo.hub import Hub
    from trajevo.fsutil import read_json, iter_jsonl
    url, _ = upstream
    monkeypatch.setenv("FAKE_REWARDKIT", "1")
    monkeypatch.setenv("FAKE_NO_STREAM", "1")
    monkeypatch.setenv("FAKE_PROBE", "1")
    f = tmp_path / "feedback.md"
    f.write_text(FEEDBACK, encoding="utf-8")
    cfgpath = tmp_path / "exec.yaml"
    config = make_config(tmp_path, url, feedback_source=f,
        agents={"roles": {"author": {"env_passthrough": ["FAKE_REWARDKIT"]}}},
        executor={"command": ["{python}", str(RUN_DOCKER), "--config", str(cfgpath), "--model", "{model}",
                              "--run-id", "{handoff_id}-{attempt}", "{handoff}", "{out}"],
                  "solve_command": ["{python}", str(RUN_DOCKER), "solve", "--config", str(cfgpath),
                                    "--solution", "{solution}", "{handoff}", "{out}"],
                  "env_passthrough": ["FAKE_UPSTREAM_KEY", "FAKE_NO_STREAM", "FAKE_PROBE"]},
        execution={"local_verifier": False, "runtime_command": ["{python}", str(RUN_DOCKER), "check",
                    "--config", str(cfgpath), "--dir", "{dir}", "--dockerfile", "{dockerfile}"]},
        hub={"local_session": True, "tasks_per_scenario": 1, "max_rounds": 0, "session_restarts": 0,
             "max_containers": 2})
    _config(tmp_path, url)  # install the container fake harness after writing the orchestration config
    result = await Hub(config, only=["1"]).run()
    assert result["export"]["n_accepted"] == 1, result
    root = config.run_root
    records = list(iter_jsonl(root / "export/sft.jsonl"))
    assert len(records) == 2
    reward = read_json(root / "scenarios/s01/rounds/flaky-ledger/r0/cal/oracle/verification/logs/verifier/reward.json")
    assert "passed" not in reward  # actual native Reward Kit format, not a mock contract
    assert (root / "export/tasks/s01-flaky-ledger/tests/test.sh").read_text().startswith("rewardkit")


async def test_author_container_with_minimal_host_environment(tmp_path, upstream):
    """Exercise docker cp and the read-only reports mount through the real scenario wrapper."""
    import yaml
    from trajevo.agent import minimal_env
    url, _ = upstream
    cfgpath = _config(tmp_path, url)
    cfg = yaml.safe_load(cfgpath.read_text())
    cfg["env"] = {"command": ["python3", "-c", """import json, os
from pathlib import Path
assert Path(os.environ['CLAUDE_CONFIG_DIR'], 'skills/author-task/SKILL.md').is_file()
assert Path('/work/reports/marker').read_text() == 'host-owned'
assert {p.name for p in Path('/work').iterdir()} == {'tasks', 'materials', 'reports'}
assert not Path('/benchmark_texts').exists()
assert not Path('/feedback.md').exists()
assert not Path('/work/../benchmark_texts').exists()
try:
    Path('/work/reports/marker').write_text('changed')
except OSError:
    pass
else:
    raise AssertionError('reports mount is writable')
Path('/work/tasks/created').write_text('ok')
print(json.dumps({'ok': True}))
"""]}
    cfgpath.write_text(yaml.safe_dump(cfg))
    bundle = tmp_path / "bundle"
    (bundle / "benchmark_texts").mkdir(parents=True)
    (bundle / "benchmark_texts/private.txt").write_text("private source task")
    (bundle / "feedback.md").write_text("host feedback")
    work = bundle / "scenarios/s03/work"
    for sub in ("tasks", "materials", "reports"):
        (work / sub).mkdir(parents=True)
    (work / "reports/marker").write_text("host-owned")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("test scenario startup")
    out = bundle / "scenarios/s03/session"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(REPO / "skills/exec-env/scripts/run_env.py"), "--config", str(cfgpath),
        "--work", str(work), "--prompt", str(prompt), "--model", "fake-model", "--port", "1",
        "--token", "test-only", "--scenario", "s03", "--skills", json.dumps([str(REPO / "skills/author-task")]),
        "--out", str(out), env=minimal_env(["FAKE_UPSTREAM_KEY"]),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode(errors="replace")
    assert json.loads((out / "session.stdout.json").read_text()) == {"ok": True}
    assert (work / "reports/marker").read_text() == "host-owned"
    assert (work / "tasks/created").read_text() == "ok"


async def test_model_verifier_uses_gateway_without_real_credentials(tmp_path, upstream):
    from conftest import make_config
    from trajevo.verify import verify
    from trajevo.fsutil import copy_tree
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "model-verifier")
    with (task / "task.toml").open("a") as f:
        f.write("verifier_model = true\n")
    (task / "tests/check.py").write_text('''import os, json, urllib.request
from pathlib import Path
assert 'FAKE_UPSTREAM_KEY' not in os.environ
assert os.environ['ANTHROPIC_API_KEY'] == 'trajevo-placeholder'
body = {'model': 'fake-model', 'max_tokens': 32, 'messages': [{'role':'user','content':'Judge the answer.'}]}
req = urllib.request.Request(os.environ['ANTHROPIC_BASE_URL'] + '/v1/messages',
    data=json.dumps(body).encode(), headers={'Content-Type':'application/json','x-api-key':os.environ['ANTHROPIC_API_KEY']})
with urllib.request.urlopen(req) as response:
    assert response.status == 200
Path(os.environ['VERIFIER_LOG_DIR'], 'reward.txt').write_text('1')
''', encoding="utf-8")
    cfgpath = tmp_path / "exec.yaml"
    config = make_config(tmp_path, url, execution={"local_verifier":False, "runtime_command":[
        "{python}", str(RUN_DOCKER), "check", "--config", str(cfgpath), "--dir", "{dir}",
        "--dockerfile", "{dockerfile}"]})
    attempt = tmp_path / "attempt"
    copy_tree(task / "environment/workspace", attempt / "out/workspace")
    result = await verify(config, task, attempt)
    assert result.get("passed"), result
    assert list((attempt / "verification/model_logs").rglob("*.jsonl"))


async def test_verifier_outer_timeout_cleans_named_container(tmp_path, upstream):
    from conftest import make_config
    from trajevo.verify import verify
    from trajevo.fsutil import copy_tree
    import hashlib
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "timeout-verifier")
    (task / "tests/test.sh").write_text("sleep 120\n", encoding="utf-8", newline="\n")
    cfgpath = tmp_path / "exec.yaml"
    config = make_config(tmp_path, url, executor={"timeout_s":3}, execution={"local_verifier":False,
        "runtime_command":["{python}",str(RUN_DOCKER),"check","--config",str(cfgpath),"--dir","{dir}","--dockerfile","{dockerfile}"]})
    attempt = tmp_path / "attempt"
    copy_tree(task / "environment/workspace", attempt / "out/workspace")
    result = await verify(config, task, attempt)
    assert not result["graded"]
    token = hashlib.sha256(str((attempt / "verification").resolve()).encode()).hexdigest()[:16]
    assert not _leftovers(token)


@pytest.mark.parametrize("judge", ["anthropic/claude-opus-4-6", "openai/gpt-5-mini"])
async def test_real_rewardkit_llm_judge_through_gateway(tmp_path, upstream, monkeypatch, judge):
    import fake_upstream
    from conftest import make_config
    from trajevo.verify import verify
    from trajevo.fsutil import copy_tree
    url, app = upstream
    monkeypatch.setattr(fake_upstream, "decide", lambda *args: {"text": json.dumps({"score":1,"reasoning":"fixture verdict"})})
    task = make_task(tmp_path / "tasks", "rewardkit-judge")
    (task / "tests/check.py").unlink()
    (task / "tests/test.sh").write_text('rewardkit /tests --workspace "$WORKDIR"\n', encoding="utf-8", newline="\n")
    (task / "tests/judge.toml").write_text(
        f'[judge]\njudge="{judge}"\nfiles=["/workspace/ledger-review/result.txt"]\ntimeout=30\n'
        '[[criterion]]\nid="correct"\ndescription="result.txt contains done"\ntype="binary"\n', encoding="utf-8")
    config = make_config(tmp_path, url, execution={"local_verifier":False, "runtime_command":[
        "{python}",str(RUN_DOCKER),"check","--config",str(tmp_path / "exec.yaml"),"--dir","{dir}","--dockerfile","{dockerfile}"]})
    attempt = tmp_path / "attempt"
    copy_tree(task / "environment/workspace", attempt / "out/workspace")
    (attempt / "out/workspace/result.txt").write_text("done")
    result = await verify(config, task, attempt)
    assert result.get("passed"), result
    assert app[fake_upstream.REQUESTS]
    assert all(r["body"]["model"] == "fake-model" for r in app[fake_upstream.REQUESTS])
