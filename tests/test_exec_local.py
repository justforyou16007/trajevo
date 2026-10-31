"""The example execution side (skills/exec-local/scripts/run.py) against the fake harness."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from conftest import RUN_PY, exec_config, fake_harness

from trajevo.config import ExportConfig
from trajevo.fsutil import iter_jsonl, read_json
from trajevo.tasks import handoff, load_spec
from trajevo.trajectory import analyse


VERIFY_SCRIPT = """import json, os
from pathlib import Path
p = Path('result.txt')
ok = p.is_file() and p.read_text().strip() == 'done'
logs = Path(os.environ.get('VERIFIER_LOG_DIR', '/logs/verifier'))
logs.mkdir(parents=True, exist_ok=True)
(logs / 'reward.json').write_text(json.dumps({'score': 1.0 if ok else 0.5, 'passed': ok,
    'checks': [{'id': 'correct_result', 'passed': ok, 'reason': 'result.txt must say done'}]}))
"""


def make_task(root: Path, task_id: str, mode: str = "single", tools: bool = False) -> Path:
    task = root / task_id
    (task / "environment/workspace" / "data").mkdir(parents=True)
    spec = {"id": task_id, "mode": mode, "workdir_name": "ledger-review", **({"max_turns": 3} if mode == "multi" else {})}
    (task / "task.toml").write_text('[task]\nname = "trajevo/' + task_id + '"\n[metadata]\nmode = "' + mode +
                                   '"\nworkdir_name = "ledger-review"\n' + ('max_turns = 3\n' if mode == 'multi' else ''), encoding="utf-8")
    (task / "instruction.md").write_text("Create result.txt with the word that means finished.\n", encoding="utf-8")
    (task / "solution").mkdir()
    (task / "solution/solve.sh").write_text('printf done > "$WORKDIR/result.txt"\n', encoding="utf-8")
    (task / "tests").mkdir()
    (task / "tests/test.sh").write_text('"$PYTHON" "$TESTS_DIR/check.py"\n', encoding="utf-8", newline="\n")
    (task / "tests/check.py").write_text(VERIFY_SCRIPT, encoding="utf-8")
    (task / "environment/workspace" / "data" / "abc.csv").write_text("a,b\n", encoding="utf-8")
    if mode == "multi":
        (task / "user_sim.md").write_text("SAY: Please also leave a short note for me.\nSECRET-PERSONA\n",
                                          encoding="utf-8")
    if tools:
        (task / "environment/skills" / "helper").mkdir(parents=True)
        (task / "environment/skills" / "helper" / "SKILL.md").write_text("---\nname: helper\n---\n", encoding="utf-8")
        (task / "environment/mcp").mkdir()
        (task / "environment/mcp" / "servers.json").write_text(json.dumps({"mcpServers": {"db": {
            "command": "python3", "args": ["{mcp_dir}/server.py", "--data", "{mcp_dir}/data.json"],
            "env": {"WORKDIR": "{workdir}"}}}}), encoding="utf-8")
        template = Path(__file__).resolve().parents[1] / "skills" / "mcp-template" / "scripts" / "server.py"
        (task / "environment/mcp" / "server.py").write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
        (task / "environment/mcp" / "data.json").write_text(json.dumps({"k1": "secret-row"}), encoding="utf-8")
    return task


async def run_exec(cfg: Path, handoff_dir: Path, out: Path, env: dict[str, str] | None = None) -> dict:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(RUN_PY), "--config", str(cfg), "--model", "fake-model", "--run-id", "h1-a0",
        str(handoff_dir), str(out), env={**os.environ, **(env or {})},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode(errors="replace")
    return json.loads(stdout.decode().strip().splitlines()[-1])


def _probe_harness(tmp_path: Path, url: str) -> Path:
    return exec_config(tmp_path, url, harnesses={"default": {
        "endpoint": "main", "env_passthrough": ["FAKE_PROBE"], "command": fake_harness()}})


async def test_task_without_mcp_has_no_mcp_configuration_argument(tmp_path, upstream):
    url, _ = upstream
    t = make_task(tmp_path, 'plain-task')
    handoff(t, tmp_path / 'handoff', 'plain')
    result = await run_exec(_probe_harness(tmp_path, url), tmp_path / 'handoff', tmp_path / 'out', {'FAKE_PROBE': '1'})
    assert result['status'] == 'ok'
    probe = read_json(tmp_path / 'out/workspace/.fake_probe.json')
    assert probe['mcp'] is None
    assert '--mcp-config' not in probe['argv'] and '--strict-mcp-config' in probe['argv']
    assert not (tmp_path / 'out/mcp_state').exists()


async def test_single_turn_with_skills_and_mcp(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v1", tools=True)
    handoff(task, tmp_path / "handoff", "h1")
    out = tmp_path / "out"
    result = await run_exec(_probe_harness(tmp_path, url), tmp_path / "handoff", out, {"FAKE_PROBE": "1"})
    assert result["status"] == "ok" and result["turns"] == 1 and result["done"]
    assert Path(result["workdir"]).name == "ledger-review"
    assert (out / "workspace" / "result.txt").read_text(encoding="utf-8") == "done"
    assert (out / "workspace" / "data" / "abc.csv").exists()  # workspace/ mapped into the working dir
    assert (out / "mcp_state" / "server.py").exists()  # the MCP dir comes back for the judge
    probe = read_json(out / "workspace" / ".fake_probe.json")
    assert Path(probe["cwd"]).name == "ledger-review" and "s01-v1" not in probe["cwd"]
    # the task's skills are installed, MCP placeholders resolved, the key never reaches the agent
    assert probe["skills"] == ["helper"]
    server = probe["mcp"]["mcpServers"]["db"]
    assert Path(server["args"][0]).is_absolute() and server["args"][0].endswith("server.py")
    assert Path(server["env"]["WORKDIR"]).name == "ledger-review"
    assert "FAKE_UPSTREAM_KEY" not in probe["env_keys"]
    assert probe["settings"]["env"]["ANTHROPIC_AUTH_TOKEN"] == "trajevo-placeholder"
    assert probe["settings"]["model"] == "fake-model"
    assert not any(p.startswith(("skills", "mcp")) for p in probe["listing"])  # not in the working dir
    entries = list(iter_jsonl(out / "gateway.jsonl"))
    assert {e["kind"] for e in entries} == {"agent"} and all(e["run_id"].startswith("h1-a0") for e in entries)
    report, _ = analyse(task, load_spec(task), out, ExportConfig(max_tokens=None))
    assert report["status"] == "ok" and report["clean"], report


async def test_multi_turn_hides_the_script_from_the_agent(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v2", mode="multi")
    handoff(task, tmp_path / "handoff", "h2")
    out = tmp_path / "out"
    result = await run_exec(_probe_harness(tmp_path, url), tmp_path / "handoff", out, {"FAKE_PROBE": "1"})
    assert result["status"] == "ok" and result["turns"] == 2 and result["done"]
    assert (out / "workspace" / "followup_2.txt").exists()
    # nothing that only the simulator may read is next to the agent
    assert not any(p.name in ("user_sim.md", "handoff.json") for p in (tmp_path / "exec-scratch").rglob("*"))
    entries = list(iter_jsonl(out / "gateway.jsonl"))
    assert [e["kind"] for e in entries].count("sim") == 2
    assert not any("SECRET-PERSONA" in json.dumps(e["request"]) for e in entries if e["kind"] == "agent")
    report, _ = analyse(task, load_spec(task), out, ExportConfig(max_tokens=None))
    assert report["clean"] and report["turns"] == 2, report


async def test_turn_limit_and_broken_handoff(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v3", mode="multi")
    (task / "user_sim.md").write_text("REPEAT: one more change please\n", encoding="utf-8")
    handoff(task, tmp_path / "handoff", "h3")
    cfg = exec_config(tmp_path, url)
    result = await run_exec(cfg, tmp_path / "handoff", tmp_path / "out")
    assert result["status"] == "ok" and result["turns"] == 3 and not result["done"]
    report, _ = analyse(task, load_spec(task), tmp_path / "out", ExportConfig(max_tokens=None))
    assert "the simulated user did not end the dialogue" in report["issues"]

    (tmp_path / "handoff" / "workspace" / "data" / "abc.csv").write_text("tampered", encoding="utf-8")
    result = await run_exec(cfg, tmp_path / "handoff", tmp_path / "out2")
    assert result["status"] == "error" and "does not match" in result["error"]
    report, _ = analyse(task, load_spec(task), tmp_path / "out2", ExportConfig(max_tokens=None))
    assert report["status"] == "infra_error"


async def test_empty_sim_reply_is_asked_again_then_fails(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    task = make_task(tmp_path / "tasks", "s01-v2", mode="multi")
    script = (task / "user_sim.md").read_text(encoding="utf-8")
    (task / "user_sim.md").write_text(script + "\nFILTERED: once\n", encoding="utf-8")
    handoff(task, tmp_path / "handoff", "h4")
    result = await run_exec(exec_config(tmp_path, url), tmp_path / "handoff", tmp_path / "out")
    assert result["status"] == "ok" and result["turns"] == 2 and result["done"], result
    report, _ = analyse(task, load_spec(task), tmp_path / "out", ExportConfig(max_tokens=None))
    assert report["clean"], report

    (task / "user_sim.md").write_text(script + "\nFILTERED: always\n", encoding="utf-8")
    handoff(task, tmp_path / "handoff2", "h5")
    result = await run_exec(exec_config(tmp_path, url, sim={"endpoint": "sim", "retries": 1}),
                            tmp_path / "handoff2", tmp_path / "out2")
    assert result["status"] == "error" and "no reply in 2 tries" in result["error"], result
    report, _ = analyse(task, load_spec(task), tmp_path / "out2", ExportConfig(max_tokens=None))
    assert report["status"] == "infra_error"  # re-run, not counted against the agent


def test_scratch_below_claude_md_is_refused(tmp_path: Path) -> None:
    from run import scratch_problems

    (tmp_path / "home" / ".claude").mkdir(parents=True)
    (tmp_path / "home" / ".claude" / "CLAUDE.md").write_text("personal", encoding="utf-8")
    assert any("CLAUDE.md" in p for p in scratch_problems(tmp_path / "home" / "scratch"))
    assert scratch_problems(tmp_path / "elsewhere") == [] or all("home" not in p for p in scratch_problems(tmp_path / "elsewhere"))
