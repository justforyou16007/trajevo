"""direction-ledger helper: what was practised, what it exported, and what the evaluation said.

    python skills/direction-ledger/scripts/ledger.py record --run-root R --iter N
    python skills/direction-ledger/scripts/ledger.py eval --run-root R --iter N --file eval_summary.json
    python skills/direction-ledger/scripts/ledger.py summary --run-root R [--with-eval eval_summary.json --iter N]
    python skills/direction-ledger/scripts/ledger.py summary --events events.jsonl ...   # from a copy (in a session)

``<run_root>/ledger/events.jsonl`` is append-only and written only by this script.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path


def _events_path(run_root: Path) -> Path:
    return run_root / "ledger" / "events.jsonl"


def _append(run_root: Path, event: dict) -> None:
    path = _events_path(run_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({**event, "at": time.time()}, ensure_ascii=False) + "\n")


def _read(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def record(run_root: Path, iteration: int) -> dict:
    iter_dir = run_root / f"iter_{iteration:03d}"
    directions = (_read(iter_dir / "feedback" / "directions.json") or {}).get("directions", [])  # type: ignore[union-attr]
    difficulty = _read(iter_dir / "curate" / "difficulty.json") or {}
    if isinstance(difficulty, dict) and isinstance(difficulty.get("tasks"), dict):
        difficulty = difficulty["tasks"]
    tasks = {}
    for task in sorted(p for p in (iter_dir / "tasks").glob("*") if (p / "direction.json").exists()):
        direction = _read(task / "direction.json") or {}
        rate = difficulty.get(task.name) if isinstance(difficulty, dict) else None
        if isinstance(rate, dict):
            rate = rate.get("pass_rate")
        tasks[f"iter_{iteration:03d}/tasks/{task.name}"] = {
            "direction": direction.get("id"), "category": direction.get("category"),  # type: ignore[union-attr]
            "derived_from": direction.get("derived_from"), "round": direction.get("round"),  # type: ignore[union-attr]
            "pass_rate": rate if isinstance(rate, (int, float)) else None}
    exported: dict[str, int] = {}
    sft = iter_dir / "export" / "sft.jsonl"
    if sft.exists():
        for line in sft.read_text(encoding="utf-8").splitlines():
            if line.strip():
                category = json.loads(line).get("meta", {}).get("category") or "?"
                exported[category] = exported.get(category, 0) + 1
    event = {"type": "iteration", "iter": iteration, "exported": exported, "tasks": tasks,
             "directions": [{k: d.get(k) for k in ("id", "category", "kind", "derived_from", "round", "continues")}
                            for d in directions]}
    _append(run_root, event)
    return event


def _check_scores(scores: object) -> dict:
    if not isinstance(scores, dict) or not scores:
        raise SystemExit("eval summary must be a non-empty {category: {score, n}} object")
    for category, value in scores.items():
        if not isinstance(value, dict) or not isinstance(value.get("score"), (int, float)):
            raise SystemExit(f"{category}: expected {{\"score\": number, \"n\": int}}")
    return scores


def record_eval(run_root: Path, iteration: int, file: Path) -> dict:
    scores = _check_scores(json.loads(file.read_text(encoding="utf-8")))
    event = {"type": "eval", "iter": iteration, "scores": scores}
    _append(run_root, event)
    return event


def _root(task: str, parents: dict[str, str | None]) -> str:
    seen = set()
    while parents.get(task) and task not in seen:
        seen.add(task)
        task = parents[task]  # type: ignore[assignment]
    return task


def summary(events_file: Path, max_chars: int = 1000, pending_eval: tuple[int, dict] | None = None) -> str:
    """``pending_eval``: this iteration's evaluation, not recorded yet (feedback reads the
    summary before the operator records it)."""
    events = _events(events_file)
    iterations = {e["iter"]: e for e in events if e["type"] == "iteration"}  # last record per iteration wins
    evals = {e["iter"]: e["scores"] for e in events if e["type"] == "eval"}
    if pending_eval is not None:
        evals[pending_eval[0]] = pending_eval[1]
    practised: dict[str, list[int]] = {}
    exported: dict[str, int] = {}
    parents: dict[str, str | None] = {}
    for it, event in sorted(iterations.items()):
        for d in event["directions"]:
            practised.setdefault(d.get("category") or "?", []).append(it)
        for task, info in event["tasks"].items():
            parents[task] = info.get("derived_from")
        for category, n in event["exported"].items():
            exported[category] = exported.get(category, 0) + n
    lineages: dict[str, tuple[int, str]] = {}  # root -> (deepest round, kind of the last derivation)
    for it, event in sorted(iterations.items()):
        for d in event["directions"]:
            if d.get("derived_from"):
                root = _root(d["derived_from"], parents)
                depth = d.get("round") or 0
                if depth >= lineages.get(root, (0, ""))[0]:
                    lineages[root] = (depth, d.get("kind") or "?")
    lines = ["# 方向记录（category | 练过的轮 | 导出条数 | 测评 前→后）"]
    for category in sorted(set(practised) | {c for s in evals.values() for c in s}):
        rounds = sorted(set(practised.get(category, [])))
        scores = [(it, s[category]["score"]) for it, s in sorted(evals.items()) if category in s]
        after = [sc for it, sc in scores if rounds and it > rounds[0]]
        before = [sc for it, sc in scores if not rounds or it <= rounds[0]]
        if not before and len(after) >= 2:  # practised before any evaluation (seed directions)
            before, after = after[:1], after[1:]
        mark, trend = "?", "-"
        if before and after:
            mark = "✔" if after[-1] > before[-1] else "✘"
            trend = f"{before[-1]:.2f}→{after[-1]:.2f}"
        elif scores:
            trend = f"{scores[-1][1]:.2f}"
        lines.append(f"{mark} {category} | {','.join(map(str, rounds)) or '-'} | {exported.get(category, 0)} | {trend}")
    if lineages:
        lines.append("## 派生链条（原题 → 已到第几轮，最近一次是加难还是降难）")
        lines += [f"- {root}: {depth} ({kind})" for root, (depth, kind) in sorted(lineages.items())]
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text[: max_chars - 40].rsplit("\n", 1)[0]
        text = f"{cut}\n(+{text.count(chr(10)) - cut.count(chr(10))} more lines)"
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("record", "eval"):
        p = sub.add_parser(name)
        p.add_argument("--run-root", required=True)
        p.add_argument("--iter", type=int, required=True)
        if name == "eval":
            p.add_argument("--file", required=True)
    p = sub.add_parser("summary")
    where = p.add_mutually_exclusive_group(required=True)
    where.add_argument("--run-root")
    where.add_argument("--events", help="a copy of <run_root>/ledger/events.jsonl")
    p.add_argument("--with-eval", help="this iteration's eval_summary.json, not recorded yet")
    p.add_argument("--iter", type=int, help="the iteration of --with-eval")
    p.add_argument("--max-chars", type=int, default=1000)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if args.cmd == "summary":
        if args.with_eval and args.iter is None:
            raise SystemExit("--with-eval needs --iter")
        pending = (args.iter, _check_scores(json.loads(Path(args.with_eval).read_text(encoding="utf-8")))) \
            if args.with_eval else None
        events = Path(args.events) if args.events else _events_path(Path(args.run_root))
        print(summary(events, args.max_chars, pending))
        return 0
    run_root = Path(args.run_root)
    result = record(run_root, args.iter) if args.cmd == "record" else record_eval(run_root, args.iter, Path(args.file))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
