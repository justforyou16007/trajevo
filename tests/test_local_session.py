"""Producer sessions as CLI processes. Claude Code runs live behind a relay that passes on messages
while it works; its state is read from the relay and the event stream."""
import asyncio
import json
import sys
import time

import pytest

from conftest import TESTS, config
from trajevo.agents.local import LocalSession, resolve, transcript
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store


def session(tmp_path, mode="ok", offline=False):
    cfg = config(sessions={"claude": [sys.executable, str(TESTS / "fakes/fake_claude.py")]})
    store = Store.create(tmp_path / "runs/r", cfg, "request")
    work = tmp_path / "work"
    work.mkdir()
    store.data["actors"]["a-a001"] = {"role": "producer", "workspace": str(work), "location": "local", "offline": offline}
    log = tmp_path / "received.jsonl"
    write_json(store.layout.env / "a-a001.json", {"FAKE_MODE": mode, "FAKE_ARGV_LOG": str(log),
                                                        "ANTHROPIC_BASE_URL": "http://127.0.0.1:1/r/a/agent/producer"})
    return store, LocalSession(store, cfg, "a-a001"), log


def received(log):
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


async def settle(client, limit=30):
    for _ in range(int(limit / 0.2)):
        state = await client.poll()
        if state["status"] != "running":
            return state
        await asyncio.sleep(0.2)
    directory = client.dir
    raise AssertionError(f"the session did not settle: {state} relay={client.relay_state()} alive={client.alive()} "
                         f"inbox={[p.name for p in (directory / 'inbox').glob('*')]} sent={[p.name for p in (directory / 'sent').glob('*')]}")


async def test_a_live_session_answers_messages_in_one_process(tmp_path):
    store, client, log = session(tmp_path)
    assert await client.start("Read the brief.") is True and await client.start("again") is False
    assert (await settle(client))["status"] == "idle"
    inbox = tmp_path / "inbox.md"
    inbox.write_text("message", encoding="utf-8")
    await client.send(inbox)
    assert (await settle(client))["status"] == "idle"
    first, second = received(log)
    assert first["argv"] == second["argv"]  # one process answered both
    argv = first["argv"]
    assert argv[argv.index("--session-id") + 1] == store.data["actors"]["a-a001"]["session"]
    assert "--input-format" in argv and "--disallowedTools" not in argv
    assert first["message"] == "Read the brief." and str(inbox) in second["message"]
    text = transcript(store.layout.sessions / "a-a001")
    assert "[tool] Write" in text and "[result] written" in text and text.count("[turn ended] ok") == 2
    await client.stop()


async def test_a_message_reaches_a_session_while_it_works(tmp_path):
    store, client, log = session(tmp_path, mode="sleep")
    await client.start("long work")
    await asyncio.sleep(1)
    assert (await client.poll())["status"] == "running"
    note = tmp_path / "note.md"
    note.write_text("hand something in", encoding="utf-8")
    await client.send(note)  # no waiting for the turn to end
    sent = store.layout.sessions / "a-a001/sent"
    for _ in range(50):
        if len(list(sent.glob("*.json"))) == 2:
            break
        await asyncio.sleep(0.1)
    assert len(list(sent.glob("*.json"))) == 2 and (await client.poll())["status"] == "running"  # handed over mid-turn
    await client.stop()


async def test_an_offline_session_gets_no_network_tools(tmp_path):
    store, client, log = session(tmp_path, offline=True)
    await client.start("derive")
    await settle(client)
    argv = received(log)[0]["argv"]
    assert argv[argv.index("--disallowedTools") + 1:argv.index("--disallowedTools") + 3] == ["WebFetch", "WebSearch"]
    await client.stop()


async def test_a_failed_answer_reads_as_an_error_and_a_crash_resumes_the_session(tmp_path):
    store, client, log = session(tmp_path, mode="error")
    await client.start("work")
    state = await settle(client)
    assert state["status"] == "error" and "529 overloaded" in state["last_error"]
    await client.stop()
    store, client, log = session(tmp_path / "crash", mode="crash")
    await client.start("work")
    for _ in range(100):
        if not client.alive():
            break
        await asyncio.sleep(0.2)
    state = await client.poll()
    assert state["status"] == "error" and state["turn"].startswith("1.")
    note = tmp_path / "again.md"
    note.write_text("continue", encoding="utf-8")
    write_json(store.layout.env / "a-a001.json", {**json.loads((store.layout.env / "a-a001.json").read_text()), "FAKE_MODE": "ok"})
    await client.send(note)  # its process ended: a new one resumes the session with this message
    assert (await settle(client))["status"] == "idle"
    resumed = received(log)[-1]["argv"]
    assert resumed[resumed.index("--resume") + 1] == store.data["actors"]["a-a001"]["session"]
    await client.stop()


async def test_a_live_session_survives_its_client_and_is_stopped_by_pid(tmp_path):
    store, client, _ = session(tmp_path, mode="sleep")
    await client.start("long work")
    await asyncio.sleep(1)
    later = LocalSession(Store(store.root), client.config, "a-a001")  # a new supervisor finds it by its pid
    assert (await later.poll())["status"] == "running"
    started = time.monotonic()
    await later.stop()
    assert not later.alive() and time.monotonic() - started < 20


async def test_a_session_recorded_only_in_its_pid_file_is_still_watched(tmp_path):
    store, client, _ = session(tmp_path, mode="sleep")
    await client.start("long work")
    recorded = dict(store.data["actors"]["a-a001"]["process"])
    store.data["actors"]["a-a001"].pop("process")  # a crash between the pid file and run.json
    store.data["actors"]["a-a001"]["turns"] = 0
    later = LocalSession(store, client.config, "a-a001")
    assert store.data["actors"]["a-a001"]["process"]["pid"] == recorded["pid"] and (await later.poll())["status"] == "running"
    await later.stop()


def test_npm_shims_resolve_to_the_program_they_run(tmp_path, monkeypatch):
    shim = tmp_path / "claude.cmd"
    shim.write_text('@ECHO off' + chr(10) + '"%dp0%' + chr(92) + 'node_modules' + chr(92) + '@anthropic-ai' + chr(92) + 'claude-code'
                    + chr(92) + 'bin' + chr(92) + 'claude.exe"   %*' + chr(10), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(shim) if name == "claude" else None)
    assert resolve(["claude", "-p"]) == [str(tmp_path / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"), "-p"]
    shim.write_text('"%_prog%"  "%dp0%' + chr(92) + 'node_modules' + chr(92) + '@openai' + chr(92) + 'codex' + chr(92) + 'bin'
                    + chr(92) + 'codex.js" %*' + chr(10), encoding="utf-8")
    monkeypatch.setattr("shutil.which", lambda name: str(shim) if name == "claude" else "/usr/bin/node")
    assert resolve(["claude"]) == ["/usr/bin/node", str(tmp_path / "node_modules/@openai/codex/bin/codex.js")]
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(ConfigError, match="not found"):
        resolve(["claude"])


async def test_sessions_autocompact_tokens_injected_for_claude_code(tmp_path):
    from trajevo.agents.deployment import Deployment
    from trajevo.agents.host import host_session
    cfg = config(sessions={"autocompact_tokens": 200000})
    store = Store.create(tmp_path / "runs/r", cfg, "req")
    store.data["services"] = {"gateway": {"port": 1}}
    dep = Deployment(store, cfg)
    await host_session(dep, "a-a001", "producer", (), "a-a001-producer", tmp_path / "w", "t")
    env = json.loads((store.layout.env / "a-a001.json").read_text(encoding="utf-8"))
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
