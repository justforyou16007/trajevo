import importlib.util
import json
from pathlib import Path

import trajevo

SOURCE = Path(trajevo.__file__).parent / "resources/skills/author-task/terminal_output.py"
spec = importlib.util.spec_from_file_location("terminal_output", SOURCE)
terminal_output = importlib.util.module_from_spec(spec)
spec.loader.exec_module(terminal_output)

SHAPE = r"SO-\d+|Total: \d+\.\d{2}"
ANSWER = "SO-1\nSO-2\nTotal: 2735.35"
LINES = ["SO-1", "SO-2", "Total: 2735.35"]


def logs(tmp_path, *steps):
    (tmp_path / "trajectory.json").write_text(json.dumps({"schema_version": "ATIF-v1.7", "steps": list(steps)}), encoding="utf-8")
    return tmp_path


def user(text):
    return {"step_id": 1, "source": "user", "message": text}


def command(output, line="print(total)"):
    # The shape Harbor writes for Claude Code: the result, then a labelled copy of it.
    return {"step_id": 2, "source": "agent", "message": "",
            "tool_calls": [{"function_name": "Bash", "arguments": {"command": line}}],
            "observation": {"results": [{"content": f'{output}\n\n[stdout]\n{output}\n[metadata] {{"noOutputExpected": false}}'}]}}


def reply(text):
    return {"step_id": 3, "source": "agent", "message": text}


def printed(root):
    return terminal_output.printed_lines(SHAPE, root)


def test_command_output_is_read_without_the_copy_harbor_appends(tmp_path):
    root = logs(tmp_path, user("Print the audit"), command(ANSWER))
    assert printed(root) == LINES
    assert terminal_output.outputs(root)[0] == [ANSWER]


def test_a_reply_with_prose_or_a_partial_summary_does_not_replace_the_command_output(tmp_path):
    # A real solver wrapped its correct answer in prose; a correct run must not be rejected.
    prose = f"```\n{ANSWER}\n```\n\nChecked: 3316 (25 days) qualifies; 3322 is exactly 7 days."
    assert printed(logs(tmp_path, command(ANSWER), reply(prose))) == LINES
    assert printed(logs(tmp_path, command(ANSWER), reply("Total: 2735.35"))) == LINES


def test_an_answer_given_only_in_a_reply_counts(tmp_path):
    root = logs(tmp_path, command("id,total"), reply(f"Result:\n\n```\n{ANSWER}\n```\n\nThat is all."))
    assert printed(root) == LINES


def test_a_later_command_corrects_an_earlier_draft(tmp_path):
    assert printed(logs(tmp_path, command("Total: 1.00"), command(ANSWER), command("no answer here"))) == LINES


def test_output_that_only_looks_like_the_log_copy_is_kept(tmp_path):
    for output in ("Total: 10.00\n\n[stdout]\nTotal: 20.00", "status\n\n[metadata]\nTotal: 20.00"):
        step = {"source": "agent", "observation": {"results": [{"content": output}]}}
        assert "Total: 20.00" in printed(logs(tmp_path, step))


def test_windows_line_endings_still_match(tmp_path):
    assert printed(logs(tmp_path, command("SO-1\r\nTotal: 12.34\r\n"))) == ["SO-1", "Total: 12.34"]


def test_stderr_after_the_copy_goes_with_it(tmp_path):
    step = {"source": "agent", "observation": {"results": [{"content": f"{ANSWER}\n\n[stdout]\n{ANSWER}\n[stderr]\nwarn\n[metadata] {{}}"}]}}
    assert printed(logs(tmp_path, step)) == LINES


def test_the_instruction_example_and_the_command_text_never_count(tmp_path):
    root = logs(tmp_path, user("Format example:\nTotal: 1234.56"), command("done", line='echo "\nTotal: 9.99"'))
    assert printed(root) == []


def test_oracle_output_counts_unless_a_real_trajectory_exists(tmp_path):
    (tmp_path / "oracle.txt").write_text(ANSWER + "\n", encoding="utf-8")
    assert printed(tmp_path) == LINES
    logs(tmp_path, command("no answer here"))  # a solver cannot pass by planting oracle.txt
    assert printed(tmp_path) == []


def test_a_nop_run_has_no_output(tmp_path):
    assert printed(tmp_path) == [] and printed(tmp_path / "missing") == []


def test_content_parts_are_supported(tmp_path):
    step = {"source": "agent", "message": [{"type": "text", "text": "thinking"}],
            "observation": {"results": [{"content": [{"type": "text", "text": ANSWER}, {"type": "image", "source": {}}]}]}}
    assert printed(logs(tmp_path, step)) == LINES


def test_the_skill_documents_the_hook_this_helper_reads_from():
    skill = (SOURCE.parent / "SKILL.md").read_text(encoding="utf-8")
    assert terminal_output.LOGS.as_posix() in skill and "p=/logs/agent/$f" in skill and "trajectory.json oracle.txt" in skill
    assert "printed_lines" in skill


def test_a_final_answer_is_the_last_reply_not_what_commands_printed(tmp_path):
    root = logs(tmp_path, user("Which order breaches the policy?"), command("SO-7\nSO-9"),
                reply("Checking the register first."), command("SO-9"), reply("SO-9 breaches it: it exceeds the 5% cap."))
    assert terminal_output.final_answer(root) == "SO-9 breaches it: it exceeds the 5% cap."
    (tmp_path / "silent").mkdir()
    silent = logs(tmp_path / "silent", user("Which order?"), command("SO-7"), reply("   "))
    assert terminal_output.final_answer(silent) == ""  # printing is not answering


def test_the_reference_answers_through_its_output_and_a_nop_has_no_answer(tmp_path):
    (tmp_path / "oracle.txt").write_text("SO-9 breaches the cap\n", encoding="utf-8")
    assert terminal_output.final_answer(tmp_path) == "SO-9 breaches the cap"
    assert terminal_output.final_answer(tmp_path / "missing") == ""
