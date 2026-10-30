"""The main flow against fakes: feedback.md + materials -> scenarios -> variants -> tasks ->
executions -> judges -> export."""

from __future__ import annotations

import json
from pathlib import Path

import fake_upstream
from conftest import FIXTURES, make_config

from trajevo.fsutil import iter_jsonl, read_json
from trajevo.pipeline import Layout, Pipeline, run_collect, run_feedback


def _outcomes(lay: Layout, task_id: str) -> list[dict]:
    return [o for o in (read_json(p) for p in sorted(lay.attempts(task_id).glob("*/outcome.json")))
            if not o.get("superseded")]


async def test_full_iteration(tmp_path: Path, upstream) -> None:
    url, app = upstream
    config = make_config(tmp_path, url)
    result = await Pipeline(config, 1).run()
    lay = Layout.of(config.run_root, 1)

    # inputs: the material copied from a benchmark text is excluded before any agent sees it
    inputs = read_json(lay.inputs)
    assert list(inputs["excluded"]) == ["web/forum-post.txt"]
    assert [r["file"] for r in iter_jsonl(lay.materials_index)] == ["verify/checklist.md"]

    # layers: ids assigned by code; quotas 3 + 3 + 2 = max_tasks 8
    scenarios = lay.scenarios()
    assert [s["id"] for s in scenarios] == ["s01", "s02", "s03"]
    items = {i["id"]: i for i in lay.items()}
    assert sorted(items) == ["s01-v1", "s01-v2", "s01-v3", "s02-v1", "s02-v2", "s02-v3", "s03-v1", "s03-v2"]
    assert items["s03-v1"]["mode"] == "multi" and items["s01-v1"]["scenario_id"] == "s01"
    states = {s["id"]: s for s in result["tasks"]}
    normal, hard, long_, tools, leak, docker, chat, chatter = sorted(states)

    # the builder only got the material its variant selected; the task id never reaches it
    spec = read_json(lay.task(normal) / "task.json")
    assert spec["id"] == normal and spec["workdir_name"] == "normal-project" and spec["data_sources"]
    real = lay.task(normal) / "workspace" / "docs" / "checklist.md"
    assert real.read_bytes() == (FIXTURES / "materials" / "verify" / "checklist.md").read_bytes()
    used = read_json(lay.work(normal) / "build.json")["materials"]
    assert used == [{"file": "verify/checklist.md", "use": "as_is", "ok": True, "matched": ["workspace/docs/checklist.md"]}]
    # task types: skills / MCP exactly where the scenario asks for them
    assert (lay.task(normal) / "skills").is_dir() and not (lay.task(normal) / "mcp").exists()
    assert (lay.task(tools) / "skills").is_dir() and (lay.task(tools) / "mcp").is_dir()
    assert not (lay.task(chat) / "skills").exists() and not (lay.task(chat) / "mcp").exists()

    # the leaky task never passes the leakage check, however often it is rebuilt
    build = read_json(lay.work(leak) / "build.json")
    assert not build["ok"] and any("benchmark" in p for p in build["problems"]) and not lay.task(leak).exists()

    # handoff: by component, no rubric, no internal id
    manifest = read_json(lay.work(tools) / "handoff" / "handoff.json")
    assert {c["kind"] for c in manifest["components"]} == {"instruction", "workspace", "skill", "mcp"}
    assert not (lay.work(tools) / "handoff" / "rubric.json").exists()
    assert tools not in json.dumps(manifest) and manifest["workdir_name"] == "tools-project"
    docker_kinds = {c["kind"] for c in read_json(lay.work(docker) / "handoff" / "handoff.json")["components"]}
    assert "dockerfile" in docker_kinds
    chat_handoff = read_json(lay.work(chat) / "handoff" / "handoff.json")
    assert chat_handoff["mode"] == "multi" and "user_sim" in {c["kind"] for c in chat_handoff["components"]}

    assert all(o["passed"] and o["clean"] for o in _outcomes(lay, normal))
    assert all(not o["passed"] and o["ratio"] == 0.2 for o in _outcomes(lay, hard))
    assert all(o["passed"] and o["clean"] for o in _outcomes(lay, long_)), _outcomes(lay, long_)
    assert all(o["passed"] for o in _outcomes(lay, tools) + _outcomes(lay, docker))
    for task_id in (chat, chatter):
        assert all(o["passed"] and o["clean"] for o in _outcomes(lay, task_id)), _outcomes(lay, task_id)
    trace = read_json(lay.attempts(chat) / "a0" / "trace.json")
    assert trace["turns"] == 2 and trace["result"]["done"]
    assert trace["result"]["workdir"].replace("\\", "/").endswith("/chat-project")
    transcript = (lay.attempts(chat) / "a0" / "transcript.md").read_text(encoding="utf-8")
    sim_turns = transcript.split("**user (simulated user)**")[1:]
    assert len(sim_turns) == 1 and "Please also leave a short note for me." in sim_turns[0].split("**")[0]

    # executions of different tasks overlapped (concurrency.execute = 4)
    spans = sorted((read_json(p) for p in lay.root.glob("work/*/attempts/*/exec.json")), key=lambda s: s["started"])
    assert any(b["started"] < a["ended"] for a, b in zip(spans, spans[1:]))

    sft = list(iter_jsonl(lay.export / "sft.jsonl"))
    by_task: dict[str, list[dict]] = {}
    for record in sft:
        by_task.setdefault(record["meta"]["task_id"], []).append(record)
    assert set(by_task) == {normal, long_, tools, docker, chat, chatter}
    # the long task was compacted: each attempt gives a main and a continuation segment
    assert sorted(r["meta"]["chain_type"] for r in by_task[long_]) == ["continuation", "continuation", "main", "main"]
    # nothing of the simulated user is trained on; the agent saw only its neutral working dir name
    assert all(r["meta"]["chain_type"] != "usersim" for r in sft)
    assert not any("你在扮演" in json.dumps(r, ensure_ascii=False) for r in sft)
    chat_users = [m for m in by_task[chat][0]["messages"] if m["role"] == "user"]
    assert any("leave a short note" in str(m["content"]) for m in chat_users)

    stats = read_json(lay.export / "stats.json")
    by_id = {t["id"]: t for t in stats["tasks"]}
    assert by_id[normal]["flag"] == "too_easy" and by_id[hard]["flag"] == "unsolved"
    assert by_id[hard]["weak_items"][0]["id"] == "r1" and not by_id[leak]["built"]
    assert [s["n_built"] for s in stats["scenarios"]] == [3, 2, 2]
    assert [s["substrate"] for s in stats["scenarios"]] == ["files", "tools", "mixed"]
    assert by_id[normal]["real_files"] == ["workspace/docs/checklist.md"]
    summary = read_json(lay.export / "summary.json")
    assert summary["n_built"] == 7 and summary["n_sft"] == len(sft)

    # the upstream only ever saw the real credential, never the placeholder
    keys = {r["headers"].get("x-api-key") for r in app[fake_upstream.REQUESTS]}
    assert keys == {"real-upstream-secret"}


async def test_stages_and_resume(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url, generation={"max_scenarios": 1, "variants_per_scenario": 1, "max_tasks": 1},
                         pipeline={"attempts": 1})
    lay = Layout.of(config.run_root, 1)
    generated = await Pipeline(config, 1).run(("generate",))
    assert generated["tasks"][0]["built"] and not lay.attempts("s01-v1").exists()
    await Pipeline(config, 1).run(("execute",))
    assert (lay.attempts("s01-v1") / "a0" / "trace.json").exists()
    assert not (lay.attempts("s01-v1") / "a0" / "outcome.json").exists()
    exec_record = lay.attempts("s01-v1") / "a0" / "exec.json"
    before = exec_record.stat().st_mtime_ns
    result = await Pipeline(config, 1).run()
    assert exec_record.stat().st_mtime_ns == before  # nothing executed twice
    # a missing trace report is analysed again from out/, not executed again
    (lay.attempts("s01-v1") / "a0" / "trace.json").unlink()
    await Pipeline(config, 1).run(("execute", "accept"))
    assert exec_record.stat().st_mtime_ns == before and (lay.attempts("s01-v1") / "a0" / "trace.json").exists()
    assert result["scenarios"] == {"skipped": "scenarios exist"} and result["export"]["n_sft"] == 1


async def test_feedback_and_collect_commands(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url)
    out = tmp_path / "inputs" / "feedback.md"
    record = await run_feedback(config, out, FIXTURES / "results")
    assert record["ok"] and "Read 1 result files" in out.read_text(encoding="utf-8")
    materials = tmp_path / "inputs" / "materials"
    result = await run_collect(config, out, materials, 2)
    assert [c["ok"] for c in result["collectors"]] == [True, True]
    assert sorted(p.name for p in materials.iterdir()) == ["c0", "c1"]
    assert (materials / "c1" / "verify" / "notes-2.md").exists()


async def test_leaky_inputs(tmp_path: Path, upstream) -> None:
    import pytest

    from trajevo.config import ConfigError

    url, _ = upstream
    bench = (FIXTURES / "task_texts" / "bench-001.txt").read_text(encoding="utf-8")
    feedback = tmp_path / "feedback.md"
    feedback.write_text(f"# Feedback\n\nThe model failed this task: {bench}\n", encoding="utf-8")
    config = make_config(tmp_path, url, feedback=str(feedback))
    with pytest.raises(ConfigError, match="feedback.md is too similar"):
        await Pipeline(config, 1).run(("generate",))
    materials = tmp_path / "materials"
    (materials / "a").mkdir(parents=True)
    (materials / "a" / "x.md").write_text("harmless", encoding="utf-8")
    (materials / "a" / "y.md").write_text("also harmless", encoding="utf-8")
    (materials / "manifest.jsonl").write_text(
        json.dumps({"file": "a/x.md", "notes": bench}) + "\n" + json.dumps({"file": "a/y.md"}) + "\n",
        encoding="utf-8")
    config = make_config(tmp_path, url, materials_dir=str(materials))
    pipeline = Pipeline(config, 1)
    record = pipeline.screen_inputs()
    assert record["excluded"] == 1 and record["allowed"] == 1
    assert [r["file"] for r in iter_jsonl(pipeline.lay.materials_index)] == ["a/y.md"]


async def test_feedback_from_benchmarks_writes_task_texts(tmp_path: Path, upstream) -> None:
    from trajevo.pipeline import TASK_TEXTS

    url, _ = upstream
    config = make_config(tmp_path, url)
    benchmarks = tmp_path / "benchmarks.md"
    benchmarks.write_text("Target: an invoice reconciliation benchmark (github.com/example/bench)\n", encoding="utf-8")
    out, texts = tmp_path / "in" / "feedback.md", tmp_path / "texts"
    record = await run_feedback(config, out, benchmarks=benchmarks, texts_out=texts)
    assert record["ok"] and (texts / "bench-a.txt").exists() and out.exists()
    assert TASK_TEXTS == "task_texts"


async def test_feedback_reads_previous_stats(tmp_path: Path, upstream) -> None:
    url, _ = upstream
    config = make_config(tmp_path, url)
    stats = tmp_path / "stats.json"
    stats.write_text("{}", encoding="utf-8")
    out = tmp_path / "f.md"
    record = await run_feedback(config, out, None, stats)
    assert record["ok"] and "revised from stats.json" in out.read_text(encoding="utf-8")
