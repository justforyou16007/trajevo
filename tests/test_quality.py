"""The structural quality gate over exported records (`data/quality.py`)."""
import asyncio

from conftest import config, run_at
from trajevo.core.fsutil import read_json, write_json
from trajevo.data import quality

MARKERS = ["Your task is to create a detailed summary of the conversation so far"]

# A well-formed conversation: system first, ends with an assistant reply.
VALID = [
    {"role": "system", "content": "You are a solver."},
    {"role": "user", "content": "do the work"},
    {"role": "assistant", "content": "done"},
]


def _record(messages, direction="ops", segments=None, ident="abc", task="t"):
    if segments is None:
        segments = [{"kind": "main", "tools": [], "messages": messages}]
    return {"id": ident, "meta": {"task": task, "direction": direction}, "segments": segments}


# --- segment rules -----------------------------------------------------------

def test_a_well_formed_segment_passes():
    errors, warnings = quality.check_segment(VALID, MARKERS)
    assert not errors and not warnings


def test_empty_or_missing_messages_are_an_error():
    errors, _ = quality.check_segment([], MARKERS)
    assert any("缺失或为空" in e for e in errors)
    errors, _ = quality.check_segment(None, MARKERS)
    assert any("缺失或为空" in e for e in errors)


def test_a_bad_role_or_non_dict_message_is_an_error():
    errors, _ = quality.check_segment([{"role": "system", "content": "s"},
                                       {"role": "bogus", "content": "x"},
                                       {"role": "assistant", "content": "done"}], MARKERS)
    assert any("E2 role" in e for e in errors)
    errors, _ = quality.check_segment([{"role": "system", "content": "s"}, "not-a-dict",
                                       {"role": "assistant", "content": "done"}], MARKERS)
    assert any("E2 message 不是 dict" in e for e in errors)


def test_an_orphan_tool_result_and_a_missing_tool_call_id_are_errors():
    orphan = [{"role": "assistant", "content": "a",
               "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
              {"role": "tool", "tool_call_id": "c2", "content": "x"},
              {"role": "assistant", "content": "done"}]
    errors, _ = quality.check_segment(orphan, MARKERS)
    assert any("E3 tool 结果" in e for e in errors)
    missing = [{"role": "assistant", "content": "a",
                "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
               {"role": "tool", "content": "x"}, {"role": "assistant", "content": "done"}]
    errors, _ = quality.check_segment(missing, MARKERS)
    assert any("E3 tool 消息缺" in e for e in errors)


def test_a_bad_tool_call_is_an_error():
    for calls in (["not-a-dict"], [{"function": {"name": "f", "arguments": "{}"}}],
                  [{"id": "c1", "function": {"arguments": "{}"}}]):
        errors, _ = quality.check_segment([{"role": "assistant", "content": "a", "tool_calls": calls},
                                           {"role": "assistant", "content": "done"}], MARKERS)
        assert any("E4" in e for e in errors)


def test_the_last_message_must_be_assistant():
    errors, _ = quality.check_segment([{"role": "system", "content": "s"},
                                       {"role": "user", "content": "hi"}], MARKERS)
    assert any("E5" in e for e in errors)


def test_consecutive_assistant_messages_are_an_error():
    errors, _ = quality.check_segment([{"role": "assistant", "content": "a"},
                                       {"role": "assistant", "content": "b"}], MARKERS)
    assert any("E6" in e for e in errors)


def test_a_user_must_be_followed_by_assistant():
    errors, _ = quality.check_segment([{"role": "user", "content": "hi"},
                                       {"role": "tool", "tool_call_id": "c1", "content": "x"}], MARKERS)
    assert any("E7 位置" in e for e in errors)


def test_a_tool_first_message_is_an_error():
    errors, _ = quality.check_segment([{"role": "tool", "tool_call_id": "c1", "content": "x"},
                                       {"role": "assistant", "content": "done"}], MARKERS)
    assert any("E7 首条消息是 tool" in e for e in errors)


def test_consecutive_tool_results_are_legal():
    # One assistant turn carrying several tool_calls yields consecutive tool messages.
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "a",
                 "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}},
                                {"id": "c2", "function": {"name": "g", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "r1"},
                {"role": "tool", "tool_call_id": "c2", "content": "r2"},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and not warnings


def test_a_tool_result_followed_by_user_text_is_legal():
    # An Anthropic turn puts tool results before its trailing text (e.g. a system-reminder).
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "a",
                 "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "r1"},
                {"role": "user", "content": "<system-reminder>note</system-reminder>"},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and not warnings


def test_a_first_message_that_is_not_system_only_warns():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W1" in w for w in warnings)


def test_a_main_segment_shorter_than_three_messages_is_an_error():
    errors, _ = quality.check_segment(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], MARKERS, kind="main"
    )
    assert any("R1" in e for e in errors)


def test_a_main_segment_first_message_must_be_a_non_empty_system():
    errors, _ = quality.check_segment([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "a"},
        {"role": "assistant", "content": "done"},
    ], MARKERS, kind="main")
    assert any("R2" in e and "role" in e for e in errors)
    errors, _ = quality.check_segment([
        {"role": "system", "content": "  "},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "done"},
    ], MARKERS, kind="main")
    assert any("R2" in e and "content 为空" in e for e in errors)


def test_a_main_segment_second_message_must_be_user():
    errors, _ = quality.check_segment([
        {"role": "system", "content": "s"},
        {"role": "assistant", "content": "a"},
        {"role": "assistant", "content": "done"},
    ], MARKERS, kind="main")
    assert any("R3" in e for e in errors)


def test_a_non_main_segment_skips_the_minimum_shape_rules():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS, kind="subagent")
    assert not errors and any("W1" in w for w in warnings)


def test_a_compaction_marker_only_warns():
    messages = [{"role": "system", "content": "s"},
                {"role": "user", "content": MARKERS[0]},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W2" in w for w in warnings)


def test_a_final_assistant_failure_keyword_only_warns():
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "Traceback (most recent call last): ..."}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W3" in w for w in warnings)


def test_a_token_limit_hint_in_a_tool_result_only_warns():
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "a",
                 "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "context length exceeded"},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W4" in w for w in warnings)


def test_a_chinese_token_limit_hint_only_warns():
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "a",
                 "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "输入过长，超过上下文限制"},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W4" in w for w in warnings)


def test_a_failed_subagent_call_only_warns():
    messages = [{"role": "system", "content": "s"},
                {"role": "assistant", "content": "a",
                 "tool_calls": [{"id": "c1", "function": {"name": "Agent", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "the agent failed to complete"},
                {"role": "assistant", "content": "done"}]
    errors, warnings = quality.check_segment(messages, MARKERS)
    assert not errors and any("W5" in w for w in warnings)


# --- record rules (subagent) -------------------------------------------------

def test_an_import_record_without_a_subagent_segment_is_dropped():
    errors, warnings = quality.check_record(_record(VALID, direction="import"), {"import"}, MARKERS)
    assert any("缺少 subagent" in e for e in errors) and not warnings


def test_an_import_record_with_one_subagent_segment_passes():
    record = _record(VALID, direction="import", segments=[
        {"kind": "main", "tools": [], "messages": VALID},
        {"kind": "subagent", "tools": [], "messages": VALID},
    ])
    errors, _ = quality.check_record(record, {"import"}, MARKERS)
    assert not errors


def test_an_import_record_with_several_subagent_segments_only_warns():
    record = _record(VALID, direction="import", segments=[
        {"kind": "subagent", "tools": [], "messages": VALID},
        {"kind": "subagent", "tools": [], "messages": VALID},
    ])
    errors, warnings = quality.check_record(record, {"import"}, MARKERS)
    assert not errors and any("多段" in w for w in warnings)


# --- gate ---------------------------------------------------------------------

def test_gate_keeps_sound_records_and_reports_the_rest():
    cfg = config()
    good = _record(VALID, ident="g", task="good")
    broken = _record([{"role": "user", "content": "hi"}], ident="b", task="bad")
    warned = _record([
        {"role": "system", "content": "s"},
        {"role": "user", "content": MARKERS[0]},
        {"role": "assistant", "content": "done"},
    ], ident="w", task="warn")
    kept, report = quality.gate([good, broken, warned], set(), cfg)
    assert [r["id"] for r in kept] == ["g", "w"]
    assert report["checked"] == 3 and report["kept"] == 2 and report["dropped"] == 1 and report["warned"] == 1
    assert report["failed"][0]["task"] == "bad" and any("E5" in e for e in report["failed"][0]["errors"])
    assert report["warned_records"][0]["task"] == "warn"


def test_gate_drops_an_import_record_without_a_subagent():
    cfg = config()
    record = _record(VALID, direction="import", ident="i", task="op")
    kept, report = quality.gate([record], {"import"}, cfg)
    assert kept == [] and report["dropped"] == 1
    assert report["subagent_missing"] == ["op"]
    assert any("缺少 subagent" in e for e in report["failed"][0]["errors"])


# --- export embedding ---------------------------------------------------------

def _exportable(store, task="broken"):
    """An accepted task whose passing try is in the ledger, ready to be collected."""
    from test_assignments import accept
    from trajevo.production import ledger
    from trajevo.production.submit import difficulty
    key = accept(store, "ops", task, at=1)
    item = store.submission(key)
    outcome = {"graded": True, "passed": True, "score": 1}
    item["attempts"] = [outcome]
    item["difficulty"] = difficulty([outcome], config())
    store.save_submission(key, item)
    ledger.record(store, key, "submission", store.layout.submissions / f"{key}.json")
    write_json(store.layout.evaluations / key / "solver-001.json", outcome)
    ledger.record(store, key, "solver-001", store.layout.evaluations / key / "solver-001.json")
    return key


def test_export_drops_a_broken_record_and_writes_quality(tmp_path):
    from trajevo.data import export
    cfg = config()
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0),
               {"fingerprint": "bad", "tokens": None,
                "segments": [{"kind": "main", "tools": [], "messages": [{"role": "user", "content": "hi"}]}]})
    summary = export.export_run(store, cfg)
    assert summary["n_trajectories"] == 0
    assert summary["quality"]["dropped"] == 1 and summary["quality"]["checked"] == 1
    assert (store.layout.export / "sft.jsonl").read_text(encoding="utf-8") == ""
    report = read_json(store.layout.export / "quality.json")
    assert report["dropped"] == 1 and report["failed"][0]["errors"]


def test_export_skips_the_gate_when_disabled(tmp_path):
    from trajevo.data import export
    cfg = config(export={"quality_gate": False})
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0),
               {"fingerprint": "bad", "tokens": None,
                "segments": [{"kind": "main", "tools": [], "messages": [{"role": "user", "content": "hi"}]}]})
    summary = export.export_run(store, cfg)
    assert summary["n_trajectories"] == 1 and summary["quality"] is None
    assert not (store.layout.export / "quality.json").exists()


# --- CLI ----------------------------------------------------------------------

def test_check_export_command_reports_broken_records(tmp_path, monkeypatch):
    from trajevo import cli
    from trajevo.data import export
    monkeypatch.setattr(cli, "load_config", lambda path: config())
    for name in ("TRAJEVO_RUN", "TRAJEVO_DIRECTION"):
        monkeypatch.delenv(name, raising=False)
    store = run_at(tmp_path)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0),
               {"fingerprint": "bad", "tokens": None,
                "segments": [{"kind": "main", "tools": [], "messages": [{"role": "user", "content": "hi"}]}]})
    args = cli.parser().parse_args(["--project", str(tmp_path), "check-export", "run"])
    report = asyncio.run(cli.dispatch(args))
    assert report["quality"]["dropped"] == 1 and report["quality"]["failed"][0]["errors"]
