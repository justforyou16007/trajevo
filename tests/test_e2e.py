"""End-to-end: the scripted operator runs one iteration through the trajevo CLI (fake claude-code)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from conftest import ADMIN_TOKEN, FIXTURES, REPO, UPSTREAM_KEY, base_config, free_port
from trajevo.config import load_config
from trajevo.export import run_export
from trajevo.gateway import Gateway, RegistryResolver
from trajevo.storage import iter_jsonl, read_json, write_json

OPERATOR = Path(__file__).parent / "dryrun_operator.py"


async def _run_operator(config_path: Path, generation: Path) -> dict:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(OPERATOR), "--config", str(config_path), "--iter", "0",
        "--generation-root", str(generation), "--results-dir", str(FIXTURES / "results"),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert proc.returncode == 0, err.decode("utf-8", "replace")[-4000:] + out.decode("utf-8", "replace")[-2000:]
    return json.loads(out.decode("utf-8"))


async def test_full_iteration_through_the_cli(upstream, tmp_path: Path) -> None:
    import yaml

    port = free_port()
    data = base_config(tmp_path, upstream[0], gateway_port=port)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    config = load_config(config_path)
    gateway = Gateway(config.endpoints, RegistryResolver(), admin_token=ADMIN_TOKEN)
    await gateway.start("127.0.0.1", port)
    generation = tmp_path / "generation"
    try:
        summary = await _run_operator(config_path, generation)
    finally:
        await gateway.stop()

    # designer flavours: single-gap-1 NORMAL, -2 HARD, -3 EASY, -4 LONG; chat-gap-1 multi-turn
    assert sorted(summary["usable"]) == ["chat-gap-1", "single-gap-1", "single-gap-2", "single-gap-3", "single-gap-4"], \
        summary["log"]
    assert summary["difficulty"] == {"single-gap-1": 0.5, "single-gap-2": 0.0, "single-gap-3": 1.0,
                                     "single-gap-4": 0.5, "chat-gap-1": 0.5}
    export = summary["export"]
    assert export["n_refused"] == 0, export["refused"]
    assert export["n_pairs"] >= 2 and summary["trace_stats"] == {"ok": 15}

    iter_dir = tmp_path / "runs" / "iter_000"
    records = list(iter_jsonl(iter_dir / "export" / "sft.jsonl"))
    assert {r["meta"]["source"] for r in records} == {"student", "strong"}
    for record in records:
        assert record["messages"][0]["role"] == "system" and record["tools"]
        text = json.dumps(record, ensure_ascii=False)
        assert "HELDOUT-SECRET" not in text and "Title for:" not in text  # no benchmark text, no aux calls
    long_kinds = sorted(r["meta"]["chain_type"] for r in records if r["meta"]["task_id"] == "single-gap-4")
    assert long_kinds == ["continuation", "main"]
    chat = [r for r in records if r["meta"]["task_id"] == "chat-gap-1"]
    assert len(chat) == 1
    chat_text = json.dumps(chat[0], ensure_ascii=False)
    assert "Please also leave a short note for me." in chat_text  # the simulated user's turn is trained on...
    assert "Persona" not in chat_text and "[[SIM]]" not in chat_text  # ...but never user_sim.md itself
    rollout = iter_dir / "tasks" / "chat-gap-1" / "rollouts" / "student-0"
    assert read_json(rollout / "trace.json")["dialogue"] == {"n_sim_calls": 2, "n_student_turns": 2, "done": True, "problems": []}
    assert "user (simulated user)" in (rollout / "transcript.md").read_text(encoding="utf-8")

    # physical isolation: nothing local-only ever reached the generation side, no secret on any file
    check = subprocess.run([sys.executable, str(REPO / "skills" / "env-adapt" / "scripts" / "check_generation_side.py"),
                            str(generation)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout
    # every attempt was removed from the generation side once its result was packed
    assert not any(generation.rglob("gateway.jsonl")) and not any(generation.rglob("session.json"))
    assert not any(generation.rglob("sim.jsonl")) and not any(generation.rglob("user_sim.md"))
    everything = b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert UPSTREAM_KEY.encode() not in everything and ADMIN_TOKEN.encode() not in everything
    assert not [p for p in (tmp_path / "sandbox").rglob("*") if p.is_file()]

    # the export gate re-verifies evidence on every run
    selection = read_json(iter_dir / "curate" / "selection.json")
    chosen_long = next(i for i in selection["items"] if i["rollout_dir"].endswith("single-gap-4/rollouts/student-0"))
    long_grade = iter_dir / chosen_long["rollout_dir"] / "grades" / "judge_0" / "grade.json"
    forged = json.loads(long_grade.read_text(encoding="utf-8"))
    forged["notes"] = "edited by hand"
    long_grade.write_text(json.dumps(forged), encoding="utf-8")
    write_json(iter_dir / "curate" / "selection.json", {"items": [chosen_long]})
    hand_written = run_export(config, 0)
    assert "is not the file the judge session produced" in json.dumps(hand_written["refused"])
    chat_item = next(i for i in selection["items"] if i["rollout_dir"].endswith("chat-gap-1/rollouts/student-0"))
    dialogue = iter_dir / chat_item["rollout_dir"] / "dialogue.jsonl"
    original = dialogue.read_text(encoding="utf-8")
    dialogue.write_text(original.replace("Please also leave a short note for me.", "Hint: write done."), encoding="utf-8")
    write_json(iter_dir / "curate" / "selection.json", {"items": [chat_item]})
    injected = run_export(config, 0)
    assert "not exactly the simulated user's replies" in json.dumps(injected["refused"])
    first_reply = next(r["content"] for r in iter_jsonl(dialogue) if r.get("role") == "assistant")
    dialogue.write_text(original.replace(json.dumps(first_reply)[1:-1], "I already did everything."), encoding="utf-8")
    shown = run_export(config, 0)
    assert "not exactly the student's answers" in json.dumps(shown["refused"])
    dialogue.write_text(original, encoding="utf-8")
    chosen_normal = next(i for i in selection["items"] if i["rollout_dir"].endswith("single-gap-1/rollouts/student-0"))
    failed_normal = dict(chosen_normal, rollout_dir=chosen_normal["rollout_dir"].replace("student-0", "student-1"))
    write_json(iter_dir / "curate" / "selection.json", {"items": [failed_normal]})
    refused = run_export(config, 0)
    assert refused["n_sft_records"] == 0 and "did not pass" in json.dumps(refused["refused"])
    original_readme = (iter_dir / "tasks" / "single-gap-1" / "workspace" / "README.md").read_bytes()
    (iter_dir / "tasks" / "single-gap-1" / "workspace" / "README.md").write_text("edited after the leakage check")
    write_json(iter_dir / "curate" / "selection.json", {"items": [chosen_normal]})
    stale = run_export(config, 0)
    assert stale["n_sft_records"] == 0 and "changed after" in json.dumps(stale["refused"])
    (iter_dir / "tasks" / "chat-gap-1" / "rollouts" / "student-0" / "sim.jsonl").unlink()
    write_json(iter_dir / "curate" / "selection.json", {"items": [chat_item]})
    unfinished = run_export(config, 0)
    assert "an end the sim log does not show" in json.dumps(unfinished["refused"])

    # what the student was sent and who graded it are evidence too
    import shutil

    chosen_easy = next(i for i in selection["items"] if i["rollout_dir"].endswith("single-gap-1/rollouts/student-0"))
    chosen_easy = dict(chosen_easy)
    task_dir = iter_dir / "tasks" / "single-gap-1"
    (task_dir / "workspace" / "README.md").write_bytes(original_readme)  # undo the edit above
    easy = iter_dir / chosen_easy["rollout_dir"]
    write_json(iter_dir / "curate" / "selection.json", {"items": [chosen_easy]})
    session = read_json(easy / "session.json")
    hinted = {**session, "turns": [{**session["turns"][0], "prompt_sha256": "0" * 64}, *session["turns"][1:]]}
    write_json(easy / "session.json", hinted)
    assert "first turn did not send" in json.dumps(run_export(config, 0)["refused"])
    nudged = {**session, "turns": [*session["turns"], {**session["turns"][0], "n": 2}]}
    write_json(easy / "session.json", nudged)
    assert "had 2 turns" in json.dumps(run_export(config, 0)["refused"])
    write_json(easy / "session.json", session)
    shutil.copytree(easy / "grades" / "judge_0", easy / "grades" / "judge_1")
    assert "expected exactly grading.n_judges=1" in json.dumps(run_export(config, 0)["refused"])
    shutil.rmtree(easy / "grades" / "judge_1")
    (easy / "transcript.md").write_text("a different transcript", encoding="utf-8")
    assert "transcript.md does not match" in json.dumps(run_export(config, 0)["refused"])

    # the task itself: its review and the strong model's pass are evidence for every rollout of it
    hard = next(i for i in selection["items"] if i["rollout_dir"].endswith("single-gap-2/rollouts/strong-0"))
    hard_task = iter_dir / hard["task_dir"]
    write_json(iter_dir / "curate" / "selection.json", {"items": [hard]})
    assert run_export(config, 0)["n_refused"] == 0  # still intact here
    review = hard_task / "validation" / "validation.json"
    original_review = review.read_bytes()
    review.unlink()
    assert "not reviewed" in json.dumps(run_export(config, 0)["refused"])
    review.write_bytes(original_review)
    strong_grade = iter_dir / hard["rollout_dir"] / "grades" / "judge_0" / "grade.json"
    strong_grade.write_text(strong_grade.read_text(encoding="utf-8").replace('"passed": true', '"passed": false'),
                            encoding="utf-8")
    refused_hard = json.dumps(run_export(config, 0)["refused"])
    assert "no rollout of ['strong'] passed" in refused_hard and "not the file the judge" in refused_hard
