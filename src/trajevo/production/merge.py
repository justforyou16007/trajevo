"""`trajevo merge <name> <run>...`: the exports of several runs as one dataset, in
`exports/<name>/` of the project.

Each run's export must be complete (its manifest present and its files matching it). Records keep
their run in `meta.run`; tasks, environments and base contexts are copied once. A task that repeats
one of an earlier run in the list (the same reference solution, or a request mostly the same, as
`trajevo submit` judges within a run) is left out with its records and named in `summary.json`:
runs made since the library existed already refuse such tasks when they are handed in. The manifest,
written last, names every source export by its manifest's hash."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import time

from trajevo import __version__
from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json, remove_tree, write_json
from trajevo.core.state import RUN_FORMAT, Layout
from trajevo.data.export import file_hashes
from trajevo.evaluation.leakage import LeakageIndex

EXPORTS = Path("exports")
LINES = ("sft.jsonl", "trajectories.jsonl", "rollouts.jsonl")
SESSION_LINES = ("summaries.jsonl", "sessions.jsonl")
RL_LINES = ("rl_tasks.jsonl", "rl_rollouts.jsonl")  # an RL run's: their task is at the top level


def complete(export: Path) -> dict:
    """A run's export, checked against its manifest; its manifest."""
    path = export / "manifest.json"
    if not path.is_file():
        raise ConfigError(f"{export} has no manifest: it is still being written, or the run has not exported")
    manifest = read_json(path)
    for name, recorded in manifest["files"].items():
        file = export / name
        if not file.is_file() or file.stat().st_size != recorded["bytes"] or \
                hashlib.sha256(file.read_bytes()).hexdigest() != recorded["sha256"]:
            raise ConfigError(f"{export / name} does not match its manifest; export the run again")
    return manifest


def repeats(sources: list[tuple[str, Path]], config: Config) -> dict[tuple[str, str], dict]:
    """Tasks that repeat a task of an earlier run in the list, by (run, task key)."""
    from trajevo.production.submit import request_text, solution_digest
    kept: list[tuple[str, str, Path]] = []  # (label, run, task dir) of the runs before
    found = {}
    for run, export in sources:
        mine = []
        docs = [(label, request_text(path)) for label, _, path in kept]
        index = LeakageIndex.build([doc for doc in docs if doc[1].strip()], config.leakage.ngram)
        digests = {solution_digest(path): label for label, _, path in kept}
        for task in sorted((export / "tasks").iterdir()) if (export / "tasks").is_dir() else []:
            digest, text = solution_digest(task), request_text(task)
            if digest and digest in digests:
                found[(run, task.name)] = {"repeats": digests[digest], "why": "the same reference solution"}
            elif text.strip():
                (covered, name), (repeated, other) = index.closest(text), index.nearest(text)
                score, closest = max((covered, name), (repeated, other), key=lambda pair: pair[0])
                if score > config.leakage.max_sibling_containment:
                    found[(run, task.name)] = {"repeats": closest, "why": f"request overlap {score}"}
            if (run, task.name) not in found:
                mine.append((f"{run}/{task.name}", run, task))
        kept += mine
    return found


def merge(project: Path, name: str, run_names: list[str], config: Config) -> dict:
    from trajevo.interfaces.runs import run_root
    if len(set(run_names)) < 2:
        raise ConfigError("name at least two different runs")
    out = project.resolve() / EXPORTS / name
    run_root(project, name)  # the same naming rules as a run
    sources, manifests = [], {}
    for run in run_names:
        layout = Layout(run_root(project, run))
        if not layout.run_json.is_file():
            raise ConfigError(f"no run named {run}")
        manifests[run] = complete(layout.export)
        sources.append((run, layout.export))
    dropped = repeats(sources, config)
    if out.exists():
        remove_tree(out)  # made from the runs' exports, so made again whole
    out.mkdir(parents=True)
    counts: dict[str, Counter] = {}
    ids: Counter = Counter()
    trajectories: Counter = Counter()  # by (run, direction)
    tasks: set[str] = set()
    known: dict[str, dict] = {}  # hashes of files copied unchanged, from their export's manifest
    for run, export in sources:
        count = counts.setdefault(run, Counter())
        for file in LINES + SESSION_LINES + RL_LINES:
            if file not in LINES and not (export / file).is_file():
                continue
            with (export / file).open(encoding="utf-8") as lines, (out / file).open("a", encoding="utf-8", newline="\n") as merged:
                for line in lines:
                    record = json.loads(line)
                    if (run, record["task"] if file in RL_LINES else record["meta"]["task"]) in dropped:
                        count[f"{file} left out"] += 1
                        continue
                    if file in RL_LINES:
                        record["run"] = run
                    else:
                        record["meta"] = {**record["meta"], "run": run}
                    merged.write(json.dumps(record, ensure_ascii=False) + "\n")
                    count[file] += 1
                    if file == "trajectories.jsonl":
                        ids[record["id"]] += 1
                        trajectories[(run, record["meta"]["direction"])] += 1
                        tasks.add(record["meta"]["task"])
        for folder in ("tasks", "environments", "bases"):
            for item in sorted((export / folder).iterdir()) if (export / folder).is_dir() else []:
                if folder == "tasks" and (run, item.name) in dropped:
                    continue
                target = out / folder / item.name
                if target.exists():
                    continue  # tasks, environments and contexts are named by their content
                target.parent.mkdir(parents=True, exist_ok=True)
                copy_tree(item, target) if item.is_dir() else target.write_bytes(item.read_bytes())
                prefix = f"{folder}/{item.name}"
                known.update({name: entry for name, entry in manifests[run]["files"].items()
                              if name == prefix or name.startswith(prefix + "/")})
    if duplicates := [ident for ident, number in ids.items() if number > 1]:
        raise ConfigError(f"trajectories appear twice: {duplicates[:5]}")
    summary = {"runs": {run: {"records": dict(counts[run]),
                              "trajectories_by_direction": {direction: number for (owner, direction), number
                                                            in sorted(trajectories.items()) if owner == run}}
                        for run in run_names},
               "accepted_tasks": len(tasks),
               "n_trajectories": sum(ids.values()),
               "left_out": [{"run": run, "task": task, **why} for (run, task), why in sorted(dropped.items())]}
    write_json(out / "summary.json", summary)
    write_json(out / "manifest.json", {
        "trajevo": __version__, "run_format": RUN_FORMAT, "merged": name, "written_at": time.time(),
        "sources": [{"run": run, "run_id": manifests[run].get("run_id"), "trajevo": manifests[run].get("trajevo"),
                     "run_format": manifests[run].get("run_format"),
                     "config_sha256": manifests[run].get("config_sha256"),
                     "manifest_sha256": hashlib.sha256((export / "manifest.json").read_bytes()).hexdigest()}
                    for run, export in sources],
        "files": file_hashes(out, known)})
    return {"out": str(out), **summary}
