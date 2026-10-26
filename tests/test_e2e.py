"""End-to-end: full iterations with fake CLIs and a fake model server."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from conftest import free_port
from fake_upstream import REQUESTS
from trajevo.config import load_config
from trajevo.loop import run_iteration
from trajevo.storage import RunLayout, iter_jsonl, read_json


def _all_text(root: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in root.rglob("*") if p.is_file())


async def test_full_iteration(upstream, write_config, tmp_path: Path) -> None:
    url, _app = upstream
    config = load_config(write_config(url))

    summary = await run_iteration(config, 0)

    assert "incomplete" not in summary
    assert summary["eval"]["splits"]["diagnostic"]["n_attempts"] == 1
    assert summary["eval"]["splits"]["heldout"]["tasks"] == ["held-a"]
    assert summary["feedback"]["source"] == "seed"
    assert summary["design"]["n_tasks"] == 4
    assert summary["validate"]["n_usable"] == 4
    assert summary["rollout"]["n_rollouts"] == 16 and summary["rollout"]["by_status"] == {"ok": 16}
    assert summary["grade"]["n_graded"] == 16

    iter_dir = tmp_path / "runs" / "iter_000"
    difficulty = read_json(iter_dir / "curate" / "difficulty.json")
    routes = {t["task_id"].split("-")[-1]: t["route"] for t in difficulty["tasks"]}
    # designer flavours: 1 NORMAL (p=0.5), 2 HARD (p=0), 3 EASY (p=1), 4 LONG (p=0.5, compaction)
    assert routes == {"1": "student", "2": "strong_fallback", "3": "too_easy", "4": "student"}
    long_task = next(t for t in difficulty["tasks"] if t["task_id"].endswith("-4"))
    assert long_task["mean_compactions"] == 1

    records = list(iter_jsonl(iter_dir / "export" / "sft.jsonl"))
    sources = {r["meta"]["source"] for r in records}
    assert sources == {"student", "strong"}
    for record in records:
        assert record["messages"][0]["role"] == "system"
        assert record["tools"], "tool schemas must be kept"
        assert record["meta"]["chain_type"] in {"main", "continuation", "compaction", "subagent"}
        assert 0 < record["meta"]["n_tokens"] < 32768
        assert not record["messages"][-1].get("tool_calls") or record["meta"]["compacted"] is False
        text = json.dumps(record)
        assert "Generate a title" not in text  # aux call excluded
        assert "HELDOUT-SECRET" not in text
    # every exported rollout passed
    for record in records:
        rollout_dir = iter_dir / record["meta"]["rollout"]
        assert read_json(rollout_dir / "outcome.json")["passed"] is True
        assert read_json(rollout_dir / "rollout.json")["exportable"] is True
    # LONG task rollouts are exported as two consecutive segments: compacted main + continuation
    long_records = [r for r in records if r["meta"]["task_id"].endswith("-4")]
    by_rollout: dict[str, list[dict]] = {}
    for r in long_records:
        by_rollout.setdefault(r["meta"]["rollout"], []).append(r["meta"])
    assert by_rollout
    for metas in by_rollout.values():
        kinds = sorted((m["segment_idx"], m["chain_type"], m["compacted"]) for m in metas)
        assert [k[1] for k in kinds] == ["main", "continuation"]
        assert kinds[0][2] is True
    # reasoning from streamed responses survives
    assert any("reasoning_content" in m for r in records for m in r["messages"])

    pairs = list(iter_jsonl(iter_dir / "export" / "pairs.jsonl"))
    assert pairs and all(p["chosen"]["messages"] != p["rejected"]["messages"] for p in pairs)
    assert len(list(iter_jsonl(config.pool_path))) == len(records)

    # Held-out content lives only outside run_root; run_root just has aggregates.
    assert "HELDOUT-SECRET" not in _all_text(tmp_path / "runs")
    assert "HELDOUT-SECRET" in _all_text(tmp_path / "heldout_runs")
    report = read_json(iter_dir / "eval" / "report.json")
    assert report["student_model"] == "fake-student" and report["served_models"] is None
    # Scratch space is cleaned up.
    assert not [p for p in (tmp_path / "sandbox").rglob("*") if p.is_file()]


async def test_rerun_skips_done_stages(upstream, write_config) -> None:
    url, app = upstream
    config = load_config(write_config(url))
    await run_iteration(config, 0)
    calls_after_first = len(app[REQUESTS])

    summary = await run_iteration(config, 0)

    assert all(v.get("skipped") == "already done" for k, v in summary.items() if k != "train_hook")
    assert len(app[REQUESTS]) == calls_after_first


async def test_endpoint_outage_stops_and_resumes(upstream, write_config, tmp_path: Path) -> None:
    url, _app = upstream
    dead = load_config(write_config(f"http://127.0.0.1:{free_port()}"))

    summary = await run_iteration(dead, 0)

    assert summary["incomplete"] == "eval" and "infrastructure" in summary["eval"]["error"]
    layout = RunLayout(dead.run_root, 0)
    assert not layout.stage_done("eval") and not layout.stage_done("feedback")

    healthy = load_config(write_config(url))
    summary = await run_iteration(healthy, 0)
    assert "incomplete" not in summary and summary["eval"]["splits"]["heldout"]["pass_rate"] is not None
    assert layout.stage_done("export")


async def test_force_invalidates_later_stages_and_prereqs(upstream, write_config) -> None:
    url, _app = upstream
    config = load_config(write_config(url))
    with pytest.raises(ValueError, match="needs 'validate'"):
        await run_iteration(config, 0, only=["rollout"])
    await run_iteration(config, 0)
    layout = RunLayout(config.run_root, 0)

    summary = await run_iteration(config, 0, only=["curate"], force=True)

    assert "n_tasks" in summary["curate"] and layout.stage_done("curate")
    assert not layout.stage_done("export")  # invalidated, runs again next time
    assert layout.stage_done("grade")


async def test_second_iteration_uses_feedback_agent(upstream, write_config, tmp_path: Path) -> None:
    url, _app = upstream
    config = load_config(write_config(url))
    await run_iteration(config, 0)

    summary = await run_iteration(config, 1, only=["eval", "feedback", "design"])

    assert summary["feedback"]["source"] == "feedback"
    assert summary["eval"]["heldout_delta"] == 0 and summary["eval"]["heldout_comparable"] is True
    copied = tmp_path / "runs" / "iter_001" / "feedback" / "input"
    assert (copied / "difficulty.json").exists()
    assert (copied / "diagnostic" / "diag-a" / "rollouts").exists()
    assert not (copied / "heldout").exists()
    assert (tmp_path / "heldout_runs" / "iter_001" / "held-a").exists()


async def test_train_hook_receives_quoted_paths(upstream, write_config, tmp_path: Path) -> None:
    url, _app = upstream
    script = tmp_path / "hook dir" / "hook.py"
    script.parent.mkdir()
    out = tmp_path / "hook_args.json"
    script.write_text(f"import json,sys; json.dump(sys.argv[1:], open({str(out)!r}, 'w'))", encoding="utf-8")
    exe = f'"{sys.executable}"' if sys.platform == "win32" else sys.executable
    cmd = f'{exe} "{script}" $sft_path $iter ${{HOME}}'
    config = load_config(write_config(url, hooks={"train_cmd": cmd}))

    summary = await run_iteration(config, 0)

    assert summary["train_hook"]["returncode"] == 0
    args = json.loads(out.read_text(encoding="utf-8"))
    assert Path(args[0]) == config.run_root / "iter_000" / "export" / "sft.jsonl" and args[1] == "0"
    out.unlink()
    again = await run_iteration(config, 0, only=["export"], force=True)  # identical data
    assert again["train_hook"]["skipped"] and not out.exists()
