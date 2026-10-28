"""sim (local simulated user) and trace (deterministic rollout verdicts)."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import Env, start_env
from trajevo import sim, spawn, trace
from trajevo.storage import iter_jsonl, read_json, write_json

USER_SIM = "Persona: busy manager. Secret detail: budget is 42k.\nSAY: Also add a note please.\nSAY: Thanks, one more check.\n"


async def test_sim_follows_script_logs_locally_and_finishes(env: Env, tmp_path: Path) -> None:
    rollout = tmp_path / "local" / "rollouts" / "student-0"
    dialogue, log = rollout / "dialogue.jsonl", rollout / "sim.jsonl"
    user_sim = tmp_path / "local" / "user_sim.md"
    user_sim.parent.mkdir(parents=True, exist_ok=True)
    user_sim.write_text(USER_SIM, encoding="utf-8")
    sim.init_dialogue(dialogue, "Write the report.")
    with pytest.raises(sim.SimError, match="already exists"):
        sim.init_dialogue(dialogue, "again")
    first = await sim.next_turn(env.config, dialogue, user_sim, log, "Report written.", 1)
    second = await sim.next_turn(env.config, dialogue, user_sim, log, "Note added.", 2)
    third = await sim.next_turn(env.config, dialogue, user_sim, log, "Checked.", 3)
    assert first == {"done": False, "message": "Also add a note please.", "n_sim_calls": 1}
    assert second["message"] == "Thanks, one more check." and third["done"] is True
    again = await sim.next_turn(env.config, dialogue, user_sim, log, "Checked.", 3)
    assert again["done"] is True  # finished dialogues stay finished
    entries = list(iter_jsonl(log))
    assert len(entries) == 3 and {e["kind"] for e in entries} == {"sim"} and {e["endpoint"] for e in entries} == {"teacher"}
    assert "42k" in entries[0]["request"]["messages"][0]["content"]  # user_sim.md only in the local sim log
    assert "42k" not in dialogue.read_text(encoding="utf-8")
    roles = [t.get("role") for t in iter_jsonl(dialogue) if t.get("role")]
    assert roles == ["user", "assistant", "user", "assistant", "user", "assistant"]


async def test_sim_turn_limit_is_enforced(upstream, tmp_path: Path) -> None:
    e = await start_env(tmp_path, upstream, rollout={"sim_system_file": str(Path(__file__).parent / "fixtures" / "sim_contract.md"),
                                                     "max_turns": 2, "sim_endpoint": "teacher"})
    user_sim = tmp_path / "user_sim.md"
    user_sim.write_text("REPEAT: not yet\n", encoding="utf-8")
    dialogue, log = tmp_path / "d.jsonl", tmp_path / "sim.jsonl"
    try:
        sim.init_dialogue(dialogue, "go")
        results = [await sim.next_turn(e.config, dialogue, user_sim, log, f"reply {n}", n) for n in (1, 2, 3)]
    finally:
        await e.gateway.stop()
    assert [r.get("limit_reached", False) for r in results] == [False, True, True]  # answer to turn 2 is never delivered
    assert len(list(iter_jsonl(log))) == 2  # no model call past the limit


async def test_sim_needs_contract_and_dialogue(env: Env, tmp_path: Path) -> None:
    with pytest.raises(sim.SimError, match="sim init"):
        await sim.next_turn(env.config, tmp_path / "missing.jsonl", tmp_path / "u.md", tmp_path / "s.jsonl", "x", 1)
    bare = env.config.model_copy(update={"rollout": env.config.rollout.model_copy(update={"sim_system_file": None})})
    sim.init_dialogue(tmp_path / "d.jsonl", "go")
    (tmp_path / "u.md").write_text("x", encoding="utf-8")
    from trajevo.config import ConfigError

    with pytest.raises(ConfigError, match="sim_system_file"):
        await sim.next_turn(bare, tmp_path / "d.jsonl", tmp_path / "u.md", tmp_path / "s.jsonl", "reply", 1)


# --- trace ---------------------------------------------------------------------------------


def _task(tmp_path: Path, instruction: str) -> Path:
    task = tmp_path / "gen" / "task"
    (task / "workspace").mkdir(parents=True)
    (task / "instruction.md").write_text(instruction, encoding="utf-8")
    return task


async def test_trace_of_a_clean_rollout(env: Env, tmp_path: Path) -> None:
    out = tmp_path / "gen" / "rollouts" / "student-0"
    await spawn.run_rollout(env.config, "student", _task(tmp_path, "[LONG] go"), out)
    report = trace.trace_rollout(env.config, out)
    assert report["status"] == "ok" and report["exportable"]
    assert report["summary"]["n_compactions"] == 1 and report["harness"] == "student"
    assert (out / "trace.json").exists() and (out / "transcript.md").read_text(encoding="utf-8").startswith("# Rollout")
    retry = tmp_path / "gen" / "rollouts" / "student-0-retry2"
    await spawn.run_rollout(env.config, "student", _task(tmp_path / "again", "[EASY] go"), retry)
    stats = trace.stats_over(env.config, [out, retry, tmp_path / "nowhere"])
    assert stats["by_status"] == {"ok": 2, "infra_error": 1} and stats["n_exportable"] == 2
    grouped = stats["attempts"][f"{out.parent.as_posix()}/student-0"]
    assert grouped["n_runs"] == 2 and grouped["statuses"] == ["ok", "ok"]


@pytest.mark.parametrize("session,calls,expected", [
    (None, {}, "infra_error"),
    ({"closed": None}, {}, "infra_error"),
    ({"closed": {"drained": False}, "turns": [{"returncode": 0}]}, {}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 0}]}, {"n_ok": 0}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 1}]}, {"last_infra_failed": True}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 0}]}, {"unsupported_protocols": ["openai_responses"]}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": None, "timed_out": True}]}, {}, "timeout"),
    ({"closed": {"drained": False}, "turns": [{"returncode": None, "timed_out": True}]}, {}, "timeout"),
    # a killed call at the end of the budget is not a serving failure; a failing server is
    ({"closed": {"drained": True}, "turns": [{"timed_out": True}]}, {"last_infra_failed": True}, "timeout"),
    ({"closed": {"drained": True}, "turns": [{"timed_out": True}]}, {"last_completed_infra_failed": True}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"timed_out": True}]}, {"n_ok": 0}, "infra_error"),
    ({"closed": {"drained": True, "registration_lost": True}, "turns": [{"timed_out": True}]}, {}, "infra_error"),
    ({"closed": {"drained": True, "registration_lost": True}, "turns": [{"returncode": 1}]}, {}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 1}]}, {}, "cli_failed"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 0, "is_error": True}]}, {}, "cli_failed"),
    ({"closed": {"drained": True}, "turns": []}, {}, "infra_error"),
    ({"closed": {"drained": True}, "turns": [{"returncode": 0}]}, {}, "ok"),
])
def test_classify(session, calls, expected) -> None:
    stats = {"n_ok": 2, "last_infra_failed": False, "last_completed_infra_failed": False, "unsupported_protocols": [],
             "last_error": None, **calls}
    assert trace.classify(session, stats, [])[0] == expected


def test_no_main_segment_is_infra() -> None:
    session = {"closed": {"drained": True}, "turns": [{"returncode": 0}]}
    stats = {"n_ok": 1, "last_infra_failed": False, "unsupported_protocols": [], "last_error": None}
    assert trace.classify(session, stats, ["no main segment"])[0] == "infra_error"


def test_trace_without_logs_and_corrupt_lines(env: Env, tmp_path: Path) -> None:
    write_json(tmp_path / "r" / "session.json", {"closed": {"drained": True}, "turns": [{"returncode": 0}]})
    report = trace.trace_rollout(env.config, tmp_path / "r")
    assert report["status"] == "infra_error" and not report["exportable"]
    (tmp_path / "r" / "gateway.jsonl").write_text('{"seq": 0, "protocol": "anthropic"\n', encoding="utf-8")
    assert "unreadable line" in " ".join(trace.analyse(env.config, tmp_path / "r")[0]["issues"])


def test_trace_requires_compaction_markers(env: Env, tmp_path: Path) -> None:
    from trajevo.config import ConfigError

    bare = env.config.model_copy(update={"environment": env.config.environment.model_copy(update={"compaction_markers": []})})
    with pytest.raises(ConfigError, match="compaction_markers"):
        trace.analyse(bare, tmp_path)


async def test_sim_retry_does_not_duplicate_the_reply(env: Env, tmp_path: Path) -> None:
    dialogue, user_sim = tmp_path / "d.jsonl", tmp_path / "user_sim.md"
    user_sim.write_text(USER_SIM, encoding="utf-8")
    sim.init_dialogue(dialogue, "go")
    broken = env.config.model_copy(update={"rollout": env.config.rollout.model_copy(update={"sim_endpoint": "student"})})
    from trajevo.gateway import AdminError

    await env.gateway.stop()  # the first attempt fails: gateway down
    with pytest.raises((sim.SimError, AdminError)):
        await sim.next_turn(broken, dialogue, user_sim, tmp_path / "s.jsonl", "my reply", 1)
    assert [t.get("role") for t in iter_jsonl(dialogue)] == ["user", "assistant"]
    await env.gateway.start("127.0.0.1", env.config.gateway.port)
    result = await sim.next_turn(env.config, dialogue, user_sim, tmp_path / "s.jsonl", "my reply", 1)
    assert result["message"] == "Also add a note please."
    assert [t.get("role") for t in iter_jsonl(dialogue) if t.get("role")] == ["user", "assistant", "user"]
    # the same call again (its output was lost): the answer is replayed, nothing is called or recorded
    again = await sim.next_turn(env.config, dialogue, user_sim, tmp_path / "s.jsonl", "my reply", 1)
    assert again["replayed"] and again["message"] == result["message"]
    assert len(list(iter_jsonl(tmp_path / "s.jsonl"))) == 1
    with pytest.raises(sim.SimError, match="different reply"):
        await sim.next_turn(env.config, dialogue, user_sim, tmp_path / "s.jsonl", "another reply", 1)
    with pytest.raises(sim.SimError, match="out of order"):
        await sim.next_turn(env.config, dialogue, user_sim, tmp_path / "s.jsonl", "x", 3)
    # an identical reply on the next turn is a new turn, not a repeat
    third = await sim.next_turn(env.config, dialogue, user_sim, tmp_path / "s.jsonl", "my reply", 2)
    assert third["message"] == "Thanks, one more check." and not third.get("replayed")



async def test_a_repeated_sim_call_does_not_use_up_a_student_turn(upstream, tmp_path: Path) -> None:
    contract = str(Path(__file__).parent / "fixtures" / "sim_contract.md")
    e = await start_env(tmp_path, upstream, rollout={"sim_system_file": contract, "max_turns": 2, "sim_endpoint": "teacher"})
    user_sim = tmp_path / "user_sim.md"
    user_sim.write_text("SAY: second please\nSAY: third please\n", encoding="utf-8")
    dialogue, log = tmp_path / "d.jsonl", tmp_path / "sim.jsonl"
    try:
        sim.init_dialogue(dialogue, "go")
        first = await sim.next_turn(e.config, dialogue, user_sim, log, "reply 1", 1)
        from trajevo.storage import append_jsonl

        append_jsonl(dialogue, {"event": "sim_call", "n": 99})  # e.g. an empty answer that had to be repeated
        second = await sim.next_turn(e.config, dialogue, user_sim, log, "reply 2", 2)
    finally:
        await e.gateway.stop()
    assert first["message"] == "second please"
    assert second.get("limit_reached") and second["n_sim_calls"] == 3  # limit by student turns (2), not calls


def test_simulated_user_labels_match_whole_messages() -> None:
    from trajevo.trajectory import MAIN, USERSIM, Segment, render_transcript

    def seg(index: int, kind: str, messages: list[dict]) -> Segment:
        return Segment(index, kind, False, tuple(messages), (), index, index, 1)

    segments = [
        seg(0, MAIN, [{"role": "user", "content": "你可以使用 pandas 完成任务"}, {"role": "assistant", "content": "好"},
                      {"role": "user", "content": [{"type": "text", "text": "可以"}, {"type": "text", "text": "<reminder>"}]}]),
        seg(1, USERSIM, [{"role": "system", "content": "s"}, {"role": "assistant", "content": "可以"}]),
    ]
    transcript = render_transcript(segments)
    assert "**user**: 你可以使用 pandas" in transcript  # contains the reply but is not it
    assert "**user (simulated user)**: 可以" in transcript


def test_incomplete_workspace_is_an_issue(env: Env, tmp_path: Path) -> None:
    rollout = tmp_path / "t" / "rollouts" / "r"
    write_json(rollout / "session.json", {"closed": {"drained": True, "uncopied": ["locked.txt"]},
                                          "turns": [{"returncode": 0}]})
    write_json(rollout / ".bundle.json", {"kind": "result", "skipped": {"links": ["workspace/l"],
                                                                         "harness_files": ["workspace/AGENTS.md"]}})
    issues = trace.workspace_issues(rollout, read_json(rollout / "session.json"))
    assert len(issues) == 2 and all(i.startswith("workspace_incomplete") for i in issues)
