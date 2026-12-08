"""The field-format gate over exported samples (`data/template.py`)."""
from conftest import config, run_at
from trajevo.core.fsutil import read_json, write_json
from trajevo.data import template

# A well-formed OpenAI-chat sample: string contents, string arguments, top-level reasoning_content.
VALID = [
    {"role": "system", "content": "You are a solver."},
    {"role": "user", "content": "do it"},
    {"role": "assistant", "content": None, "reasoning_content": "plan",
     "tool_calls": [{"id": "c1", "type": "function",
                     "function": {"name": "Bash", "arguments": '{"cmd": "ls"}'}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "a.py"},
    {"role": "assistant", "content": "done"},
]
TOOLS = [{"type": "function", "function": {"name": "Bash", "description": "run", "parameters": {}}}]


def _record(messages, tools=None, direction="ops", segments=None, ident="abc", task="t"):
    if segments is None:
        segments = [{"kind": "main", "tools": tools or [], "messages": messages}]
    return {"id": ident, "meta": {"task": task, "direction": direction}, "segments": segments}


# --- segment rules -----------------------------------------------------------

def test_a_well_formed_segment_passes():
    errors, warnings = template.check_segment(VALID, TOOLS)
    assert not errors and not warnings


def test_non_string_content_is_an_error():
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]},
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F1" in e for e in errors)


def test_dict_arguments_is_an_error():
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": [{"id": "c1", "type": "function",
                                 "function": {"name": "Bash", "arguments": {"cmd": "ls"}}}]},
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F4" in e for e in errors)


def test_a_missing_function_field_is_an_error():
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": [{"id": "c1", "type": "function"}]},
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F4" in e for e in errors)


def test_a_non_dict_message_is_an_error():
    messages = [{"role": "system", "content": "s"}, "not-a-dict",
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F7" in e for e in errors)


def test_a_non_dict_tool_call_is_an_error():
    messages = [{"role": "assistant", "content": None, "tool_calls": ["not-a-dict"]},
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F8" in e for e in errors)


def test_a_wrong_tool_call_type_is_an_error():
    messages = [{"role": "assistant", "content": None,
                 "tool_calls": [{"id": "c1", "type": "custom",
                                 "function": {"name": "Bash", "arguments": "{}"}}]},
                {"role": "assistant", "content": "done"}]
    errors, _ = template.check_segment(messages, [])
    assert any("F3" in e for e in errors)


def test_non_string_reasoning_content_is_an_error():
    messages = [{"role": "assistant", "content": "x", "reasoning_content": {"a": 1}}]
    errors, _ = template.check_segment(messages, [])
    assert any("F2" in e for e in errors)


def test_a_bad_tool_schema_and_a_non_list_are_errors():
    errors, _ = template.check_segment(VALID, [{"type": "function", "function": {"description": "no name"}}])
    assert any("F6" in e for e in errors)
    errors, _ = template.check_segment(VALID, "not-a-list")
    assert any("F5" in e for e in errors)


def test_a_reasoning_only_assistant_warns():
    messages = [{"role": "assistant", "content": None, "reasoning_content": "plan"}]
    errors, warnings = template.check_segment(messages, [])
    assert not errors and any("W1" in w for w in warnings)


# --- gate ---------------------------------------------------------------------

def test_gate_keeps_sound_records_and_reports_the_rest():
    good = _record(VALID, tools=TOOLS, ident="g", task="good")
    broken = _record([{"role": "user", "content": [{"type": "text", "text": "hi"}]},
                      {"role": "assistant", "content": "done"}], ident="b", task="bad")
    kept, report = template.gate([good, broken])
    assert [r["id"] for r in kept] == ["g"]
    assert report["checked"] == 2 and report["kept"] == 1 and report["dropped"] == 1 and report["warned"] == 0
    assert report["failed"][0]["task"] == "bad" and any("F1" in e for e in report["failed"][0]["errors"])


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


def _broken_record():
    # Structurally valid for the quality gate (system/user/assistant), but its tool-call arguments
    # are a dict, which the field-format gate (F4) must drop.
    return {
        "fingerprint": "bad",
        "tokens": None,
        "segments": [{"kind": "main", "tools": [], "messages": [
            {"role": "system", "content": "s"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "done", "tool_calls": [{
                "id": "c1", "type": "function", "function": {"name": "Bash", "arguments": {"cmd": "ls"}}
            }]},
        ]}],
    }


def test_export_keeps_a_well_formed_record(tmp_path):
    from trajevo.data import export
    cfg = config()
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0),
               {"fingerprint": "good", "tokens": None,
                "segments": [{"kind": "main", "tools": TOOLS,
                              "messages": [{"role": "system", "content": "s"},
                                           {"role": "user", "content": "hi"},
                                           {"role": "assistant", "content": "done"}]}]})
    summary = export.export_run(store, cfg)
    assert summary["n_trajectories"] == 1
    assert summary["template"]["dropped"] == 0 and summary["template"]["kept"] == 1


def test_export_drops_a_format_broken_record_and_writes_template(tmp_path):
    from trajevo.data import export
    cfg = config()
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0), _broken_record())
    summary = export.export_run(store, cfg)
    assert summary["n_trajectories"] == 0
    assert summary["template"]["dropped"] == 1 and summary["template"]["checked"] == 1
    assert (store.layout.export / "sft.jsonl").read_text(encoding="utf-8") == ""
    report = read_json(store.layout.export / "template.json")
    assert report["dropped"] == 1 and report["failed"][0]["errors"]


def test_export_skips_the_template_gate_when_disabled(tmp_path):
    from trajevo.data import export
    cfg = config(export={"template_gate": False})
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0), _broken_record())
    summary = export.export_run(store, cfg)
    assert summary["n_trajectories"] == 1 and summary["template"] is None
    assert not (store.layout.export / "template.json").exists()


def test_check_export_reports_the_template_gate(tmp_path):
    from trajevo.data import export, quality
    cfg = config()
    store = run_at(tmp_path, cfg)
    key = _exportable(store)
    write_json(export.record_path(store, key, 0), _broken_record())
    report = quality.check_export(store, cfg)
    assert report["quality"]["dropped"] == 0  # the structural gate passes the broken field shape
    assert report["template"]["checked"] == 1 and report["template"]["dropped"] == 1
    assert report["template"]["failed"][0]["errors"]


def test_an_rl_rollout_with_a_broken_field_shape_drops_the_segment_but_keeps_its_reward(tmp_path, monkeypatch):
    from trajevo.data import export
    from trajevo.production import submit as submit_module
    rl = config(mode="rl", harbor={"attempts": 4})
    store = run_at(tmp_path, rl)
    tries = [{"graded": True, "passed": True, "score": 1}, {"graded": True, "passed": False, "score": 0}]
    store.save_submission("ops-t-1", {"direction": "ops", "task": "t", "track": "harbor", "status": "accepted",
                                      "attempts": tries, "difficulty": submit_module.difficulty(tries, rl)})
    bad = [{"kind": "main", "tools": [], "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "done",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "Bash", "arguments": {"cmd": "ls"}}}]}]}]
    monkeypatch.setattr(export, "trajectory", lambda *a, **k: (bad, []))
    _, rollouts, _ = export.rl_data(store, rl, ["ops-t-1"])
    assert [r["reward"] for r in rollouts] == [1, 0]
    assert [r["segments"] for r in rollouts] == [[], []]
    assert any("F4" in p for p in rollouts[0]["problems"])
