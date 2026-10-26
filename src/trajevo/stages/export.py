"""Export: selected rollouts -> SFT JSONL (one record per trainable segment) + preference pairs.

The pool file is rebuilt from every iteration's export so re-running an export is idempotent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from trajevo.schemas import SftRecord
from trajevo.stages.common import Context
from trajevo.storage import iter_jsonl, read_json, write_jsonl
from trajevo.token_count import Counter, make_counter
from trajevo.trajectory import MAIN, TRAINABLE_KINDS


def load_segments(rollout_dir: Path) -> list[dict[str, Any]]:
    path = rollout_dir / "trajectory.json"
    return read_json(path)["segments"] if path.exists() else []


def to_records(
    rollout_dir: Path,
    entry: dict[str, Any],
    iteration: int,
    counter: Counter | None = None,
    max_tokens: int | None = None,
    dropped: dict[str, int] | None = None,
) -> list[SftRecord]:
    """One record per trainable segment; segments with issues or over ``max_tokens`` are dropped."""
    dropped = dropped if dropped is not None else {}
    records = []
    for segment in load_segments(rollout_dir):
        if segment["kind"] not in TRAINABLE_KINDS:
            continue
        if segment.get("issues"):
            dropped["issues"] = dropped.get("issues", 0) + 1
            continue
        n_tokens = counter(list(segment["messages"]), list(segment["tools"]) or None) if counter else None
        if n_tokens is not None and max_tokens is not None and n_tokens > max_tokens:
            dropped["too_long"] = dropped.get("too_long", 0) + 1
            continue
        records.append(
            SftRecord(
                messages=list(segment["messages"]),
                tools=list(segment["tools"]) or None,
                meta={
                    "iter": iteration,
                    "task_id": entry["task_id"],
                    "rollout": entry["rollout"],
                    "source": entry["source"],
                    "score": entry["score"],
                    "category": entry.get("category"),
                    "chain_type": segment["kind"],
                    "segment_idx": segment["index"],
                    "compacted": segment["compacted"],
                    "n_tokens": n_tokens,
                },
            )
        )
    return records


def _single_main(rollout_dir: Path) -> dict[str, Any] | None:
    """Pairs are only built from simple rollouts: exactly one trainable segment, the main one."""
    trainable = [s for s in load_segments(rollout_dir) if s["kind"] in TRAINABLE_KINDS]
    if len(trainable) == 1 and trainable[0]["kind"] == MAIN:
        return trainable[0]
    return None


def build_pairs(ctx: Context, selection: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_task: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for entry in selection:
        bucket = by_task.setdefault(entry["task_id"], {"chosen": [], "rejected": []})
        bucket["rejected" if entry["rejected"] else "chosen"].append(entry)
    pairs = []
    for task_id, bucket in by_task.items():
        chosen_list = [
            (e, s) for e in bucket["chosen"] if (s := _single_main(ctx.layout.iter_dir / e["rollout"]))
        ]
        if not chosen_list:
            continue
        for i, rejected in enumerate(bucket["rejected"][: ctx.config.curation.cap_per_task]):
            rejected_seg = _single_main(ctx.layout.iter_dir / rejected["rollout"])
            if rejected_seg is None:
                continue
            chosen, chosen_seg = chosen_list[i % len(chosen_list)]
            pairs.append(
                {
                    "task_id": task_id,
                    "tools": chosen_seg["tools"],
                    "chosen": {"rollout": chosen["rollout"], "source": chosen["source"], "messages": chosen_seg["messages"]},
                    "rejected": {"rollout": rejected["rollout"], "source": rejected["source"], "messages": rejected_seg["messages"]},
                }
            )
    return pairs


def rebuild_pool(ctx: Context) -> int:
    def rows():
        for path in sorted(ctx.config.run_root.glob("iter_*/export/sft.jsonl")):
            yield from iter_jsonl(path)

    return write_jsonl(ctx.config.pool_path, rows())


async def run(ctx: Context) -> dict[str, Any]:
    selection = read_json(ctx.layout.curate_dir / "selection.json")
    counter = make_counter(ctx.config.export)
    dropped: dict[str, int] = {}
    records = []
    for entry in selection:
        if not entry["rejected"]:
            records.extend(
                to_records(
                    ctx.layout.iter_dir / entry["rollout"],
                    entry,
                    ctx.layout.iteration,
                    counter,
                    ctx.config.export.max_tokens,
                    dropped,
                )
            )
    n_sft = write_jsonl(ctx.layout.export_dir / "sft.jsonl", (r.model_dump() for r in records))
    n_pairs = write_jsonl(ctx.layout.export_dir / "pairs.jsonl", build_pairs(ctx, selection))
    n_pool = rebuild_pool(ctx)
    return {
        "n_sft_records": n_sft,
        "n_rollouts": sum(not e["rejected"] for e in selection),
        "n_pairs": n_pairs,
        "dropped_segments": dropped,
        "pool_size": n_pool,
        "sft_path": str(ctx.layout.export_dir / "sft.jsonl"),
    }
