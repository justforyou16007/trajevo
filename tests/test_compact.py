"""Incremental request storage: a log stored as differences reads back exactly as it was sent."""
import json

from trajevo.data.compact import Recent, expand
from trajevo.data.trajectory import load_entries


def conversation(turns: int) -> list[dict]:
    """The requests an agent sends: its whole conversation every call, tools and system each time."""
    messages, requests = [], []
    for turn in range(turns):
        messages = [*messages, {"role": "user", "content": f"step {turn}"}]
        requests.append({"model": "m", "system": "You are an agent." * 50, "tools": [{"name": "t", "x": "y" * 500}],
                         "messages": list(messages), "max_tokens": 100 + turn % 2})
        messages = [*messages, {"role": "assistant", "content": [{"type": "text", "text": f"done {turn}"}]}]
    return requests


def store(requests: list[dict], recent: Recent | None = None, log: str = "a") -> list[dict]:
    recent = recent or Recent()
    lines = []
    for seq, request in enumerate(requests):
        stored, delta = recent.compact(log, seq, request)
        lines.append({"seq": seq, "ts": seq, "request": stored, **({"delta": delta} if delta else {})})
    return lines


def test_a_conversation_is_stored_as_its_new_messages_and_read_back_whole(tmp_path):
    requests = conversation(40)
    lines = store(requests)
    whole = sum(len(json.dumps(r)) for r in requests)
    kept = sum(len(json.dumps(line)) for line in lines)
    assert kept < whole / 8  # the conversation is stored once, not once per call
    assert lines[5]["delta"]["prefix"] == {"messages": 9} and "system" in lines[5]["delta"]["same"]
    log = tmp_path / "a.jsonl"
    log.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    assert [entry["request"] for entry in load_entries(log)] == requests


def test_interleaved_conversations_find_their_own_base():
    one = conversation(6)
    two = [{**r, "system": "Another agent.", "messages": [{**m, "content": f"other {m['content']}"} for m in r["messages"]]}
           for r in conversation(6)]
    mixed = [request for pair in zip(one, two) for request in pair]
    lines = store(mixed)
    assert lines[2]["delta"]["base"] == 0 and lines[3]["delta"]["base"] == 1  # each against its own last call
    entries = json.loads(json.dumps(lines))
    expand(entries)
    assert [entry["request"] for entry in entries] == mixed


def test_a_lost_base_marks_the_entries_that_need_it():
    lines = json.loads(json.dumps(store(conversation(4))))
    del lines[1]  # a line a crash cut off
    expand(lines)
    assert lines[0]["request"]["messages"] and lines[1].get("missing_request_base")  # seq 2 was stored against seq 1
    assert not lines[0].get("missing_request_base")


def test_a_gateway_restart_starts_again_from_a_whole_request():
    requests = conversation(4)
    first = store(requests[:2])
    later = store(requests[2:], Recent())  # a new gateway knows no earlier request
    assert "delta" not in later[0]
    lines = first + [{**line, "seq": line["seq"] + 2, **({"delta": {**line["delta"], "base": line["delta"]["base"] + 2}}
                                                        if "delta" in line else {})} for line in later]
    expand(lines)
    assert [line["request"] for line in lines] == requests


def test_a_number_never_stands_for_a_boolean():
    requests = [{"model": "m", "tools": [{"enum": [True]}], "messages": [{"role": "user", "content": [1]}]},
                {"model": "m", "tools": [{"enum": [1]}], "messages": [{"role": "user", "content": [True]}, {"role": "user", "content": "x"}]}]
    lines = json.loads(json.dumps(store(requests)))
    expand(lines)
    assert [line["request"] for line in lines] == requests
    assert type(lines[1]["request"]["tools"][0]["enum"][0]) is int and lines[1]["request"]["messages"][0]["content"][0] is True


def test_malformed_delta_is_marked_missing_request_base():
    entries = [
        {"seq": 0, "request": {"model": "m", "messages": [{"role": "user", "content": "hi"}]}},
        {"seq": 1, "request": {"messages": [{"role": "user", "content": "next"}]},
         "delta": {"base": 0, "same": ["missing_key"], "prefix": {"messages": 1}}},
        {"seq": 2, "request": {"messages": [{"role": "user", "content": "next"}]},
         "delta": {"base": 0, "same": ["model"], "prefix": {"messages": 99}}},
    ]
    expand(entries)
    assert entries[1].get("missing_request_base") is True
    assert entries[2].get("missing_request_base") is True
