from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from trajevo.data.trajectory import AUX, COMPACTION, CONTINUATION, MAIN, SUBAGENT, build_segments, render_transcript, signature

TOOLS = [{"type": "function", "function": {"name": "sh"}}]
MARKERS = ["summarize the conversation"]
SYS = {"role": "system", "content": "harness system prompt"}


def call(name: str, args: dict[str, Any], cid: str = "c") -> dict[str, Any]:
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
    ]}


def say(text: str) -> dict[str, Any]:
    return {"role": "assistant", "content": text}


def tool(text: str, cid: str = "c") -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": cid, "content": text}


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def write_log(path: Path, entries: list[tuple[list[dict], dict | None, bool]]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for seq, (messages, response, with_tools) in enumerate(entries):
            request = {"messages": messages, **({"tools": TOOLS} if with_tools else {})}
            fh.write(json.dumps({"seq": seq, "protocol": "openai_chat", "request": request,
                                 "response": {"message": response}}) + "\n")
        fh.write(json.dumps({"seq": 99, "protocol": "anthropic", "request": {}, "response": {}}) + "\n")
    return path


def test_single_chain_final_call_is_the_trajectory(tmp_path: Path) -> None:
    a1, a2 = call("sh", {"cmd": "ls"}), say("done")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([SYS, user("task"), a1, tool("files")], a2, True),
    ])
    segments = build_segments(log, MARKERS)
    assert [s.kind for s in segments] == [MAIN]
    assert segments[0].messages[-1] == a2 and len(segments[0].messages) == 5
    assert sum(s.n_calls for s in segments) == 2


def test_rewritten_history_and_reordered_args_still_link(tmp_path: Path) -> None:
    a1 = call("sh", {"cmd": "ls", "cwd": "."})
    rewritten = call("sh", {"cwd": ".", "cmd": "ls"})  # same call, keys reordered by the harness
    sys2 = {"role": "system", "content": "harness system prompt + <reminder>"}
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([sys2, user("task"), rewritten, tool("[truncated]")], say("ok"), True),
    ])
    assert [s.kind for s in build_segments(log, MARKERS)] == [MAIN]


def test_in_place_compaction_then_continuation(tmp_path: Path) -> None:
    a1 = call("sh", {"cmd": "step1"})
    summary = say("SUMMARY: step1 done, next do step2")
    a3 = call("sh", {"cmd": "step2"}, "d")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([SYS, user("task"), a1, tool("ok"), user("Please summarize the conversation")], summary, True),
        ([SYS, user("task\n\nSUMMARY: step1 done, next do step2")], a3, True),
        ([SYS, user("task\n\nSUMMARY: step1 done, next do step2"), a3, tool("ok", "d")], say("fin"), True),
    ])
    segments = build_segments(log, MARKERS)
    assert [(s.kind, s.compacted) for s in segments] == [(MAIN, True), (CONTINUATION, False)]
    assert segments[0].messages[-1]["content"] == summary["content"]
    assert sum(s.kind == COMPACTION or s.compacted for s in segments) == 1
    transcript = render_transcript(segments)
    assert "compaction summary" in transcript and "starts from a summary" in transcript


def test_standalone_compaction_call(tmp_path: Path) -> None:
    a1 = call("sh", {"cmd": "x"})
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([user("Please summarize the conversation below:\n...flattened...")], say("SUM-123: ran x, next step is y"), False),
        ([SYS, user("task. Previous summary: SUM-123: ran x, next step is y")], say("fin"), True),
    ])
    kinds = [s.kind for s in build_segments(log, MARKERS)]
    assert kinds == [MAIN, COMPACTION, CONTINUATION]


def test_parallel_subagent_and_aux_calls(tmp_path: Path) -> None:
    m1, s1 = call("task", {"p": "sub"}, "m"), call("sh", {"cmd": "grep"}, "s")
    m2, s2 = say("main done"), say("sub result")
    log = write_log(tmp_path / "g.jsonl", [
        ([user("title for: task")], say("Title"), False),  # aux
        ([SYS, user("task")], m1, True),  # main
        ([SYS, user("sub")], s1, True),  # sub-agent starts
        ([SYS, user("sub"), s1, tool("hits", "s")], s2, True),  # sub-agent continues
        ([user("title for main"), m1], say("Another title"), False),  # aux quoting main: must not join
        ([SYS, user("task"), m1, tool("sub result", "m")], m2, True),  # main continues
    ])
    segments = build_segments(log, MARKERS)
    assert [s.kind for s in segments] == [AUX, MAIN, SUBAGENT, AUX]
    main = segments[1]
    assert main.messages[-1] == m2 and main.n_calls == 2
    assert segments[2].n_calls == 2
    assert "Title" not in render_transcript(segments)


def test_failed_call_retry_joins_by_prefix(tmp_path: Path) -> None:
    a1 = call("sh", {"cmd": "x"})
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([SYS, user("task"), a1, tool("out")], None, True),  # upstream error, no response
        ([SYS, user("task"), a1, tool("out")], say("fin"), True),  # retry
    ])
    segments = build_segments(log, MARKERS)
    assert len(segments) == 1 and segments[0].n_calls == 3 and segments[0].messages[-1]["content"] == "fin"


def test_a_conversation_abandoned_after_failed_calls_is_not_the_trial(tmp_path: Path) -> None:
    a1, a2 = call("sh", {"cmd": "x"}), say("fin")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("task")], a1, True),
        ([SYS, user("task"), a1, tool("out")], None, True),  # the service went down; the trial was unscored
        ([SYS, user("task"), a1, tool("out")], None, True),
        ([SYS, user("task")], a1, True),  # the trial bought again, in the same recording
        ([SYS, user("task"), a1, tool("out")], a2, True),
    ])
    segments = build_segments(log, MARKERS)
    assert [s.kind for s in segments] == [AUX, MAIN] and segments[1].messages[-1] == a2
    first_try, second_try = say("Who am I speaking to?"), say("Hello, may I have your name?")
    log = write_log(tmp_path / "h.jsonl", [
        ([SYS, user("hello")], first_try, True),  # the next call failed upstream (400): the trial was unscored
        ([SYS, user("hello")], second_try, True),  # and bought again from the start
        ([SYS, user("hello"), second_try, user("Dana Reyes")], a2, True),
    ])
    assert [s.kind for s in build_segments(log, MARKERS)] == [MAIN]  # a retry of the same request joins
    log = write_log(tmp_path / "i.jsonl", [
        ([SYS, user("hello")], first_try, True),  # the next call failed upstream: the trial was unscored
        ([SYS, user("good morning")], second_try, True),  # bought again; a simulated user opens differently
        ([SYS, user("good morning"), second_try, user("Dana Reyes")], a2, True),
    ])
    assert [s.kind for s in build_segments(log, MARKERS, one_conversation=True)] == [AUX, MAIN]


def test_signature_and_missing_log(tmp_path: Path) -> None:
    assert signature(None) is None and signature(say("  ")) is None
    assert signature(say("a  b")) == signature(say("a b"))
    assert build_segments(tmp_path / "missing.jsonl", MARKERS) == []


def test_task_mentioning_compaction_is_not_a_compaction(tmp_path: Path) -> None:
    task = user("Implement log compaction and summarize the conversation format in README")
    a1, a2 = call("sh", {"cmd": "ls"}), say("Implemented compaction; README updated.")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, task], a1, True),
        ([SYS, task, a1, tool("files")], a2, True),
    ])
    segments = build_segments(log, ["summarize the conversation", "compact"])
    assert [(s.kind, s.compacted) for s in segments] == [(MAIN, False)]
    assert "compaction summary" not in render_transcript(segments)


def _log_entries(path: Path, entries: list[dict]) -> Path:
    with path.open("w", encoding="utf-8") as fh:
        for seq, entry in enumerate(entries):
            fh.write(json.dumps({"seq": seq, "protocol": "openai_chat", **entry}) + "\n")
    return path


def test_truncated_and_failed_calls_are_flagged(tmp_path: Path) -> None:
    from trajevo.data.trajectory import call_stats, rollout_issues

    a1 = call("sh", {"cmd": "ls"})
    req1 = {"messages": [SYS, user("task")], "tools": TOOLS}
    req2 = {"messages": [SYS, user("task"), a1, tool("files")], "tools": TOOLS}
    log = _log_entries(tmp_path / "g.jsonl", [
        {"request": req1, "status": 200, "response": {"message": a1, "finish_reason": "tool_calls"}},
        {"request": req2, "status": 502, "error": "ClientError: boom", "response": {"message": None}},
        {"request": req2, "status": 200, "response": {"message": say("partial answ"), "finish_reason": "length"}},
    ])
    segments = build_segments(log, MARKERS)
    assert len(segments) == 1 and segments[0].n_calls == 3
    assert segments[0].issues == ("truncated",)
    assert rollout_issues(segments) == ["segment 0: truncated"]
    stats = call_stats(log)
    assert stats["n_ok"] == 2 and stats["n_failed"] == 1 and not stats["last_failed"]


def test_stream_error_and_mid_action_end(tmp_path: Path) -> None:
    from trajevo.data.trajectory import rollout_issues

    a1 = call("sh", {"cmd": "ls"})
    req = {"messages": [SYS, user("task")], "tools": TOOLS}
    errored = _log_entries(tmp_path / "e.jsonl", [
        {"request": req, "status": 200, "response": {"message": {"role": "assistant", "content": None}, "error": {"message": "oom"}}},
    ])
    assert build_segments(errored, MARKERS) == []
    cut = _log_entries(tmp_path / "c.jsonl", [
        {"request": req, "status": 200, "response": {"message": a1, "finish_reason": "tool_calls"}},
    ])
    issues = rollout_issues(build_segments(cut, MARKERS))
    assert any("ended mid-action" in i for i in issues)
    bad_args = _log_entries(tmp_path / "b.jsonl", [
        {"request": req, "status": 200, "response": {"message": {"role": "assistant", "content": None, "tool_calls": [
            {"id": "x", "type": "function", "function": {"name": "sh", "arguments": '{"cmd": "l'}}]}}},
    ])
    assert "invalid_tool_arguments" in build_segments(bad_args, MARKERS)[0].issues
    unparsed = _log_entries(tmp_path / "u.jsonl", [
        {"request": req, "status": 200, "response": {"message": say('<tool_call>{"name": "sh"}</tool_call>')}},
    ])
    assert "unparsed_tool_call" in build_segments(unparsed, MARKERS)[0].issues


def test_parallel_subagents_with_identical_first_action_stay_apart(tmp_path: Path) -> None:
    a1, b1 = call("sh", {"cmd": "ls"}, "ida"), call("sh", {"cmd": "ls"}, "idb")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("main task")], call("task", {"p": "x"}, "m"), True),
        ([SYS, user("sub A")], a1, True),
        ([SYS, user("sub B")], b1, True),
        ([SYS, user("sub A"), a1, tool("files", "ida")], say("A done"), True),
        ([SYS, user("sub B"), b1, tool("files", "idb")], say("B done"), True),
    ])
    segments = build_segments(log, MARKERS)
    subs = {s.messages[1]["content"]: s.messages[-1]["content"] for s in segments if s.kind == SUBAGENT}
    assert subs == {"sub A": "A done", "sub B": "B done"}


def test_title_call_quoting_a_marker_is_aux_not_compaction(tmp_path: Path) -> None:
    task = user("Write a tool that can summarize the conversation logs")
    a1 = call("sh", {"cmd": "ls"})
    log = write_log(tmp_path / "g.jsonl", [
        ([user("Generate a title for: Write a tool that can summarize the conversation logs")],
         say("Conversation log summarizer tool"), False),
        ([SYS, task], a1, True),
        ([SYS, task, a1, tool("x")], say("done, the tool is in tool.py"), True),
    ])
    assert [s.kind for s in build_segments(log, MARKERS)] == [AUX, MAIN]


def test_history_turns_are_checked_too(tmp_path: Path) -> None:
    from trajevo.data.trajectory import rollout_issues

    raw = say('<tool_call>{"name": "sh", "arguments": {}}</tool_call>')
    a2 = call("sh", {"cmd": "ls"})
    req1 = {"messages": [SYS, user("task")], "tools": TOOLS}
    req2 = {"messages": [SYS, user("task"), raw, user("tool call not understood"), ], "tools": TOOLS}
    req3 = {"messages": [SYS, user("task"), raw, user("tool call not understood"), a2, tool("x")], "tools": TOOLS}
    log = _log_entries(tmp_path / "g.jsonl", [
        {"request": req1, "status": 200, "stream": True, "response": {"message": raw, "finish_reason": "stop"}},
        {"request": req2, "status": 200, "stream": True, "response": {"message": a2, "finish_reason": "tool_calls"}},
        {"request": req3, "status": 200, "stream": True, "response": {"message": say("all done here")}},
    ])
    (segment,) = build_segments(log, MARKERS)
    assert "history: unparsed_tool_call" in segment.issues
    assert "stream_without_finish" in segment.issues
    assert rollout_issues([segment])


def test_subagent_cut_off_mid_action_is_flagged(tmp_path: Path) -> None:
    from trajevo.data.trajectory import rollout_issues

    m1, s1 = call("task", {"p": "sub"}, "m"), call("sh", {"cmd": "grep"}, "s")
    log = write_log(tmp_path / "g.jsonl", [
        ([SYS, user("main")], m1, True),
        ([SYS, user("sub")], s1, True),  # sub-agent never continues
        ([SYS, user("main"), m1, tool("sub failed", "m")], say("main finished anyway"), True),
    ])
    issues = rollout_issues(build_segments(log, MARKERS))
    assert any("segment 1: ended mid-action" in i for i in issues)


def test_call_stats_separates_client_errors(tmp_path: Path) -> None:
    from trajevo.data.trajectory import call_stats

    req = {"messages": [SYS, user("task")], "tools": TOOLS}
    log = _log_entries(tmp_path / "g.jsonl", [
        {"request": req, "status": 200, "response": {"message": say("hi"), "finish_reason": "stop"}},
        {"request": req, "status": 400, "response": {"message": None, "raw": "maximum context length"}},
    ])
    stats = call_stats(log)
    assert stats["last_failed"] and not stats["last_infra_failed"] and stats["n_infra_failed"] == 0


def _chat_entry(seq: int, ts: float, kind: str, messages: list, response: dict, tools: bool = True) -> dict:
    return {"seq": seq, "ts": ts, "kind": kind, "protocol": "openai_chat", "status": 200,
            "request": {"messages": messages, **({"tools": TOOLS} if tools else {})},
            "response": {"message": response, "finish_reason": "stop"}}


def test_sim_log_merges_into_usersim_chains(tmp_path: Path) -> None:
    from trajevo.data.trajectory import USERSIM, rollout_issues, sim_replies

    a1, a2 = call("sh", {"cmd": "ls"}), say("report written")
    follow = "Please also add a summary table"
    a3 = say("table added")
    solver = tmp_path / "gateway.jsonl"
    solver.write_text("".join(json.dumps(e) + "\n" for e in [
        _chat_entry(0, 1.0, "agent", [SYS, user("task")], a1),
        _chat_entry(1, 2.0, "agent", [SYS, user("task"), a1, tool("x")], a2),
        _chat_entry(2, 4.0, "agent", [SYS, user("task"), a1, tool("x"), a2, user(follow)], a3),
    ]), encoding="utf-8")
    sim_sys = {"role": "system", "content": "[[SIM]] persona"}
    sim = tmp_path / "sim.jsonl"
    sim.write_text("".join(json.dumps(e) + "\n" for e in [
        _chat_entry(0, 3.0, "sim", [sim_sys, user("### user\ntask\n\n### assistant\nreport written")], say(follow), tools=False),
        _chat_entry(1, 5.0, "sim", [sim_sys, user("### assistant\ntable added")], say("great [DONE]"), tools=False),
    ]), encoding="utf-8")
    segments = build_segments([solver, sim], MARKERS)
    assert [s.kind for s in segments] == [MAIN, USERSIM, USERSIM]
    assert segments[0].n_calls == 3 and segments[0].messages[-1]["content"] == "table added"
    transcript = render_transcript(segments)
    assert f"**user (simulated user)**: {follow}" in transcript and "[[SIM]]" not in transcript
    assert sim_replies(segments) == [follow, "great [DONE]"]
    assert rollout_issues(segments) == []


def test_call_stats_only_counts_requested_kinds(tmp_path: Path) -> None:
    from trajevo.data.trajectory import call_stats

    log = tmp_path / "g.jsonl"
    log.write_text("".join(json.dumps(e) + "\n" for e in [
        _chat_entry(0, 1.0, "agent", [SYS, user("task")], say("ok")),
        {**_chat_entry(1, 2.0, "sim", [user("x")], None, tools=False), "status": 502, "error": "boom"},
        {"seq": 2, "ts": 3.0, "kind": "agent", "protocol": "future_protocol", "request": {}, "response": {}},
    ]), encoding="utf-8")
    stats = call_stats(log)
    assert stats["n_ok"] == 1 and stats["n_failed"] == 0 and not stats["last_infra_failed"]
    assert stats["unsupported_protocols"] == ["future_protocol"]
    assert call_stats(log, kinds=("sim",))["n_infra_failed"] == 1


def test_unsupported_blocks_and_foreign_models_are_not_trained(tmp_path: Path) -> None:
    from trajevo.data.trajectory import rollout_issues

    tools = [{"name": "sh", "input_schema": {"type": "object"}}]

    def entry(seq: int, model: str, messages: list, content: list) -> dict:
        return {"seq": seq, "ts": float(seq), "kind": "agent", "protocol": "anthropic", "status": 200,
                "request": {"model": model, "messages": messages, "tools": tools},
                "response": {"message": {"role": "assistant", "content": content}, "finish_reason": "end_turn"}}

    search = [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "x"}},
              {"type": "text", "text": "The answer is 42."}]
    log = tmp_path / "g.jsonl"
    log.write_text(json.dumps(entry(0, "big", [{"role": "user", "content": "task"}], search)) + "\n", encoding="utf-8")
    (segment,) = build_segments(log, MARKERS)
    assert segment.model == "big" and any("unsupported content blocks" in i for i in segment.issues)
    sub = entry(1, "small", [{"role": "user", "content": "look around the repository please"}],
                [{"type": "text", "text": "Found three files."}])
    log.write_text(json.dumps(entry(0, "big", [{"role": "user", "content": "task"}],
                                    [{"type": "text", "text": "done"}])) + "\n" + json.dumps(sub) + "\n",
                   encoding="utf-8")
    issues = rollout_issues(build_segments(log, MARKERS))
    assert any("served by 'small', not by the main model 'big'" in i for i in issues)


def test_sizes_divide_a_conversation_into_what_is_written_and_what_is_read():
    from trajevo.data.trajectory import sizes
    messages = [SYS, user("Clear the duplicate."), {**call("ledger_list", {"status": "OPEN"}), "reasoning_content": "List first."},
                tool("EX-7 EX-8"), say("Done.")]
    assert sizes(messages) == {"assistant_turns": 2, "tool_calls": 1, "reasoning_chars": 11, "content_chars": 5,
                               "tool_argument_chars": len('{"status": "OPEN"}'), "tool_result_chars": 9}


def test_failed_calls_come_from_the_recording_and_mark_their_turns(tmp_path):
    from trajevo.data.trajectory import failed_call_ids, failed_turns
    log = tmp_path / "anthropic.jsonl"
    request = {"messages": [{"role": "user", "content": "go"},
                            {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "x", "input": {}},
                                                              {"type": "tool_use", "id": "b", "name": "y", "input": {}}]},
                            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "ok"},
                                                         {"type": "tool_result", "tool_use_id": "b", "content": "no such id",
                                                          "is_error": True}]}]}
    log.write_text(json.dumps({"seq": 0, "protocol": "anthropic", "request": request, "response": {}}) + "\n", encoding="utf-8")
    assert failed_call_ids(log) == {"b"}
    messages = [user("go"), call("x", {}, "a"), tool("ok", "a"), call("y", {}, "b"), tool("no such id", "b"), say("done")]
    assert failed_turns(messages, {"b"}) == [3]
