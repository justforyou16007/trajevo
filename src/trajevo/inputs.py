"""Input preparation through skills. Task authoring belongs to the scenario session."""
from __future__ import annotations
import asyncio
import json
import shutil
import secrets
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from trajevo.agent import run_agent
from trajevo.config import Config, ConfigError
from trajevo.scenarios import feedback_problems
from trajevo.fsutil import copy_tree, iter_jsonl, remove_tree, write_json, write_jsonl
from trajevo.leakage import screen_materials
from trajevo.preparation import corpus_digest, prepared_index, prepared_inputs, reference_index, reference_info, request_for
MANIFEST = "manifest.jsonl"
MATERIAL_KINDS = ("data", "document", "code", "media", "reference")
def _quarantine(src: Path, quarantine: Path, flagged: dict[str, list[str]]) -> None:
    """Move flagged collected material out of a dir we produced and drop it from its manifest;
    the dropped rows go to the quarantine's manifest, so the material can be put back."""
    for rel in flagged:
        dst = quarantine / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src / rel), str(dst))
    write_json(quarantine / "flagged.json", flagged)
    manifest = src / MANIFEST
    if manifest.exists():
        rows = list(iter_jsonl(manifest))
        write_jsonl(manifest, [r for r in rows if str(r.get("file", "")) not in flagged])
        write_jsonl(quarantine / MANIFEST, [r for r in rows if str(r.get("file", "")) in flagged])


def check_materials(root: Path) -> list[str]:
    """Validate declared material entries; reference-only collections are allowed."""
    manifest = root / MANIFEST
    if not manifest.is_file():
        return [f"materials/{MANIFEST} is missing"]
    try:
        rows = list(iter_jsonl(manifest))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"materials/{MANIFEST} is not JSON lines: {exc}"]
    if not rows:
        return [f"materials/{MANIFEST} lists nothing"]
    problems = []
    missing = [r.get("file") if isinstance(r, dict) else repr(r)
               for r in rows if not isinstance(r, dict) or not (root / str(r.get("file", ""))).exists()]
    if missing:
        problems.append(f"materials/{MANIFEST} lists files that do not exist: {missing[:5]}")
    bad = [r.get("file") for r in rows if isinstance(r, dict) and
           (r.get("kind") not in MATERIAL_KINDS or not str(r.get("format", "")).strip())]
    if bad:
        problems.append(f"materials/{MANIFEST}: every row needs kind (one of {list(MATERIAL_KINDS)}) and format; "
                        f"missing or invalid for {bad[:5]}")
    return problems


TASK_TEXTS = "task_texts"


def check_feedback(cwd: Path, benchmark_labels: Iterable[str] = ()) -> list[str]:
    path = cwd / "feedback.md"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ["feedback.md must exist and be valid UTF-8"]
    return feedback_problems(text, benchmark_labels) if text.strip() else ["feedback.md is empty"]


async def run_feedback(config: Config, prompt: str) -> dict[str, Any]:
    """Let one agent interpret the request, write scenario feedback and declare reference scope."""
    out, texts_out = config.feedback, config.benchmark_texts_dir
    if (out.exists() and not out.is_file()) or (texts_out.exists() and not texts_out.is_dir()):
        raise ConfigError('--out must contain a feedback.md file and a benchmark_texts/ directory')
    request = request_for(prompt)
    if (config.run_root / 'data.json').exists():
        raise ConfigError('generation has already started: use a new --out directory')
    if (config.run_root / 'inputs.json').exists():
        prepared_inputs(config, prompt)
    # A bare existing path is copied for convenience. Mixed text, paths and URLs are
    # interpreted by the agent against the recorded invocation directory.
    inputs = {}
    try:
        source = Path(prompt.strip()).expanduser()
        source = (source if source.is_absolute() else Path(request['cwd']) / source).resolve()
        if source.exists():
            inputs['source' + ('' if source.is_dir() else ''.join(source.suffixes))] = source
    except (OSError, ValueError):
        pass
    # Publication changes feedback, metadata, corpus and logs. Keep all of them
    # separate from a bare source path, including hand-written feedback inputs.
    destination = config.run_root.resolve()
    if any(path.resolve() == destination or path.resolve() in destination.parents or destination in path.resolve().parents
           for path in inputs.values()):
        raise ConfigError('output directory must not overlap feedback source inputs')
    stamp = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
    run_dir = out.parent / f"{out.stem}.runs" / stamp
    run_dir.mkdir(parents=True, exist_ok=True)
    write_json(run_dir / 'request.json', request)
    lines = ["Use feedback skill to prepare feedback.md and references.json; extract task_texts/ when applicable.",
             f"Invocation directory for relative paths in the request: {request['cwd']}",
             f"Global qualifying SFT target: {config.hub.target_trajectories}",
             "A bare input path, if available, has also been copied here as: " + ', '.join(inputs),
             "User request:", prompt]
    if config.leakage.benchmark_labels:
        lines.append("Configured benchmark provenance labels (keep them out of scenario titles and generated tasks): "
                     + json.dumps(config.leakage.benchmark_labels, ensure_ascii=False))
    outputs = {'feedback.md': run_dir / 'feedback.md', 'references.json': run_dir / 'references.json'}
    def check(cwd: Path) -> list[str]:
        problems = check_feedback(cwd, config.leakage.benchmark_labels)
        try:
            reference_index(config, reference_info(cwd / 'references.json'), cwd / TASK_TEXTS)
        except (ConfigError, OSError, ValueError) as exc:
            problems.append(str(exc))
        return problems
    started = time.monotonic()
    record = await run_agent(config, 'feedback', '\n'.join(lines), inputs, outputs, run_dir / 'logs', check,
                             optional_outputs={TASK_TEXTS: run_dir / TASK_TEXTS})
    if record["ok"]:
        info = reference_info(run_dir / 'references.json')
        # inputs.json is the readiness marker. Invalidate it before any publication
        # mutation so interruption cannot pair stale provenance with new outputs.
        (config.run_root / 'inputs.json').unlink(missing_ok=True)
        if info['status'] == 'ready':
            copy_tree(run_dir / TASK_TEXTS, texts_out)
        elif texts_out.exists() and not remove_tree(texts_out):
            raise ConfigError('could not clear the previous reference corpus')
        shutil.copyfile(run_dir / "feedback.md", out)
        write_json(config.run_root / 'inputs.json', {'request': request, 'references': info,
                   'corpus_sha256': corpus_digest(texts_out)})
    record.update(duration_s=round(time.monotonic() - started, 2), run_dir=str(run_dir),
                  out=str(config.run_root), feedback=str(out), published=record["ok"], cost_kind="cli_estimate",
                  benchmark_texts=str(texts_out),
                  references=reference_info(run_dir / 'references.json') if record['ok'] else None,
                  n_task_texts=sum(p.is_file() and p.stat().st_size > 0 for p in texts_out.rglob('*.txt')) if record['ok'] else 0,
                  inputs={name: str(path) for name, path in inputs.items()})
    write_json(run_dir / "result.json", record)
    return record


async def run_collect(config: Config, feedback: Path, out: Path, n: int) -> dict[str, Any]:
    """``n`` agents with the collect / fetch-* skills in parallel -> out/c<k>/ (+ manifest.jsonl);
    material matching benchmark texts is moved to ``<out>.quarantine``."""
    index = prepared_index(config)

    async def one(k: int) -> dict[str, Any]:
        dest = out / f"c{k}"
        if dest.exists():
            return {"collector": dest.name, "ok": True, "skipped": True}
        staging = out.parent / f".{out.name}.staging" / dest.name
        prompt = (f"按 collect skill 的说明，围绕 feedback.md 采集材料，写到 materials/（含 manifest.jsonl）。"
                  f"你是第 {k + 1} 个采集者（共 {n} 个），按编号分工，避免与他人重复。\n")
        record = await run_agent(config, "collector", prompt, {"feedback.md": feedback}, {"materials": staging},
                                 out.parent / "logs", lambda cwd: check_materials(cwd / "materials"),
                                 hint=dest.name)
        if not record["ok"]:
            return {"collector": dest.name, "ok": False, "problems": record["problems"]}
        flagged = await asyncio.to_thread(screen_materials, staging, index, config.leakage)
        await asyncio.to_thread(_quarantine, staging, out.parent / f"{out.name}.quarantine" / dest.name, flagged)
        dest.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(dest)
        return {"collector": dest.name, "ok": True, "quarantined": len(flagged)}

    results = await asyncio.gather(*(one(k) for k in range(n)))
    return {"collectors": list(results)}
