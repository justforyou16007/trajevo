"""Host analysis and explicit material handoff to persistent author workspaces."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

from trajevo.core.config import Config, ConfigError, LeakageConfig
from trajevo.agents.deployment import ASSETS, Deployment, outbox
from trajevo.core.fsutil import copy_in, copy_tree, file_digest, is_link, read_json, safe_relative, write_inside, write_json
from trajevo.evaluation.leakage import LeakageIndex
from trajevo.agents.paseo import Paseo
from trajevo.core.secrets import redact as redact_run, run_secrets
from trajevo.core.state import Store, tree_digest
from trajevo.agents.threads import MODEL_ERROR_RESUMES, Thread, deliver, failed_call, failure_text, observe, resume_after_failure
from trajevo.production.wiki import Wiki, project_of


def source_paths(prompt: str, cwd: Path) -> list[Path]:
    """Suggest local inputs; the host Agent can resolve other paths itself."""
    candidates = [prompt.strip()] + re.findall(r'"[^"]+"|\x27[^\x27]+\x27|[^\s,，;；]+', prompt)
    paths = []
    for i, candidate in enumerate(candidates):
        text = candidate.strip('"\x27()[]，。；')
        if not text:
            continue
        explicit = i == 0 or candidate.startswith(('"', "'")) or any(c in text for c in ('/', '\\')) or bool(Path(text).suffix)
        if not explicit:
            continue  # ordinary words such as "runs" must never mount unrelated local directories
        if "://" in text:
            continue
        path = Path(text).expanduser()
        path = (cwd / path).resolve() if not path.is_absolute() else path.resolve()
        if path.exists() and path not in paths:
            paths.append(path)
    if not paths and len(prompt.split()) == 1 and (prompt.startswith((".", "/")) or re.match(r"^[A-Za-z]:[/\\]", prompt)):
        raise ConfigError(f"input path does not exist: {prompt}")
    return paths


def material_paths(work: Path, scene: dict) -> list[tuple[str, Path]]:
    """Only explicitly curated business materials cross into author workspaces."""
    values = scene.get("materials", [])
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ConfigError("scene materials must be a list of paths under materials/")
    result = []
    for value in values:
        relative = safe_relative(value)
        if Path(relative).parts[0] != "materials":
            raise ConfigError("author materials must be staged under analysis materials/")
        path = work / relative
        if not path.resolve().is_relative_to((work / "materials").resolve()) or any(
                is_link(parent) for parent in (path, *path.parents) if parent.is_relative_to(work)):
            raise ConfigError("author materials cannot contain links or escape materials/")
        if not path.is_file() and not path.is_dir():
            raise ConfigError(f"declared author material does not exist: {relative}")
        if path.is_dir():
            tree_digest(path)
        result.append((relative, path))
    return result


def material_digests(work: Path, scenes: list[dict]) -> dict:
    return {scene["id"]: {relative: tree_digest(path) if path.is_dir() else file_digest(path)
        for relative, path in material_paths(work, scene)} for scene in scenes}


def handoff_author(store: Store, config: Config, scene: dict, actor: dict) -> None:
    if actor.get("handoff_complete"):
        return
    analysis_work = store.analysis_workspace
    selected = material_paths(analysis_work, scene)
    expected = store.data.get("materials", {}).get(scene["id"], {})
    actual = material_digests(analysis_work, [scene])[scene["id"]]
    if actual != expected:
        raise ConfigError("analysis materials changed after preparation; use a new output directory")
    feedback = store.root / "feedback.md"
    files = [feedback] + [file for _, path in selected for file in (path.rglob("*") if path.is_dir() else [path]) if file.is_file()]
    secrets = [value.encode() for value in run_secrets(store.root, config)]
    for file in files:
        data = file.read_bytes()
        if any(secret in data for secret in secrets):
            raise ConfigError("analysis handoff contains an execution credential")
    destination = Path(actor["workspace"])
    for relative, path in selected:
        copy_in(path, destination / relative)
    shutil.copyfile(feedback, destination / "feedback.md")
    actor["handoff_complete"] = True
    store.save()


def _check_author_guidance(index: LeakageIndex, feedback: str, scenes: list[dict], cfg: LeakageConfig) -> None:
    """Original questions must not reach authors through summaries or scene instructions."""
    text = feedback + "\n" + json.dumps(scenes, ensure_ascii=False)
    score, _ = index.closest(text)
    if score > cfg.max_containment or index.copied_span(text):
        raise ConfigError("author guidance contains original task text; remove question examples and reconstruction "
                          "recipes from feedback/scenes and describe abstract business needs and capabilities")


def validate_prepared(work: Path, config: Config | None = None) -> tuple[list[dict], dict]:
    data = read_json(work / "prepared.json")
    references = data["references"]
    if references.get("failed_sources"):
        raise ConfigError("original task material could not be prepared; inspect analysis feedback")
    if not references.get("reason", "").strip():
        raise ConfigError("reference check requires a scope/reason")
    texts = work / "references/texts"
    cfg = config.leakage if config else LeakageConfig()
    index = None
    if references.get("status") == "ready":
        index = LeakageIndex.from_texts_dir(texts, cfg.ngram, cfg.min_shared_file_bytes)
        if not index.names or not any(grams and len(next(iter(grams))) >= index.n for grams in index.grams):
            raise ConfigError("reference status ready requires extracted task texts")
    elif references.get("status") != "not_applicable" or list(texts.rglob("*.txt")):
        raise ConfigError("invalid reference applicability declaration")
    scenes, ids = data.get("scenes", []), set()
    if not scenes:
        raise ConfigError("analysis produced no business scenes")
    for scene in scenes:
        name = scene.get("id", "")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", name) or name in ids:
            raise ConfigError("scene IDs must be distinct, short ASCII names")
        ids.add(name)
        if not scene.get("prompt", "").strip() or not scene.get("title", "").strip():
            raise ConfigError("each scene needs a title and self-contained guidance")
        if scene.get("idea") is not None and not (isinstance(scene["idea"], str) and re.fullmatch(r"idea:[a-z0-9][a-z0-9_-]{0,47}", scene["idea"])):
            raise ConfigError("a scene's idea is the wiki entry it tries, written idea:<slug>")
        expected = scene.get("expected_trajectories")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected < 0):
            raise ConfigError("scene expectations must be nonnegative integer counts")
        material_paths(work, scene)
    if not (work / "feedback.md").is_file():
        raise ConfigError("analysis did not write feedback.md")
    if index is not None:
        _check_author_guidance(index, (work / "feedback.md").read_text(encoding="utf-8"), scenes, cfg)
    return scenes, references


def reference_index(store: Store, config: Config) -> LeakageIndex:
    references = store.data.get("references")
    if not references:
        raise ConfigError("input preparation has not completed")
    if references["status"] == "not_applicable":
        return LeakageIndex.build([], config.leakage.ngram)
    root = store.root / "references/texts"
    if not root.is_dir() or tree_digest(root) != references["sha256"]:
        raise ConfigError("reference corpus is missing or changed; create a new run")
    return LeakageIndex.from_texts_dir(root, config.leakage.ngram, config.leakage.min_shared_file_bytes)


ANALYSIS_BRIEF = ("Your role is in CLAUDE.md / AGENTS.md in this workspace. Read request.json and prepare "
                  "feedback.md, prepared.json and any applicable reference texts and materials.")


async def prepare(store: Store, config: Config, deployment: Deployment) -> bool:
    if store.data.get("references"):
        index = reference_index(store, config)
        if index.names:
            _check_author_guidance(index, (store.root / "feedback.md").read_text(encoding="utf-8"),
                                   store.data["scenes"], config.leakage)
        Wiki(project_of(store), config).regenerate()
        return True
    sources = source_paths(store.data["prompt"], Path(store.data["cwd"]))
    store.data["status"] = "analyzing"
    store.save()
    await deployment.analysis()
    work = store.analysis_workspace
    wiki = Wiki(project_of(store), config)
    wiki.regenerate()  # what earlier analyses of this project learned, with their runs' current results
    config_path = Path(os.environ.get("TRAJEVO_CONFIG") or "configs/local.yaml")  # set by `trajevo start`
    write_json(work / "request.json", {"prompt": store.data["prompt"], "target_trajectories": store.data["target"],
        "cwd": store.data["cwd"], "workspace": str(work), "execution": "host",
        "paths": [{"source": str(p), "read_at": str(p), "kind": "directory" if p.is_dir() else "file"}
                  for i, p in enumerate(sources)],
        "wiki": {"query_pack": str(wiki.root / "query_pack.md"), "index": str(wiki.root / "index.md"),
                 "command": [sys.executable, "-m", "trajevo.cli", "wiki", "--project", str(wiki.project),
                             "--config", str(config_path.resolve()), "--run", store.root.name]}})
    role = (ASSETS / "roles/analysis.md").read_text(encoding="utf-8")
    for name in ("CLAUDE.md", "AGENTS.md"):
        write_inside(work, name, role)
    actor = store.data["actors"].setdefault("analysis", {})
    epoch = actor.setdefault("epoch", 1)
    actor.pop("model_errors", None)  # starting again is the operator's go-ahead to resume once more
    thread = Thread(store.root, "analysis")
    if not thread.has("brief", epoch):
        thread.queue("brief", ANALYSIS_BRIEF, epoch)
    store.save()
    if (store.root / "private/stop").exists():
        store.data["status"] = "stopped"
        store.save()
        return False
    client = Paseo(store, config, "analysis")
    def redact(text: str) -> str:
        return redact_run(store.root, text, config)
    limits = [value for value in (config.paseo.timeout_s,
        None if config.budget.seconds is None else max(0, config.budget.seconds - store.data.get("elapsed_s", 0)))
        if value is not None]
    deadline = time.monotonic() + min(limits) if limits else None
    try:
        while deadline is None or time.monotonic() < deadline:
            if (store.root / "private/stop").exists():
                store.data["status"] = "stopped"
                store.save()
                return False
            state = await client.poll() if actor.get("session") else {"status": "idle", "pending_permissions": []}
            if state["pending_permissions"]:
                store.data["status"] = "waiting_permission"
                store.save()
                return False
            if state["status"] == "error":
                raise RuntimeError(f"analysis Agent failed: {state['last_error']}")
            if observe(actor, state) != "running":
                # A turn a failed model call ended is resumed, not judged as the analysis's output.
                if not thread.pending() and resume_after_failure(thread, store.root, "analysis", actor) == "exhausted":
                    raise RuntimeError(f"analysis Agent stopped: its model calls failed {MODEL_ERROR_RESUMES + 1} turns "
                                       f"in a row ({failure_text(failed_call(store.root, 'analysis'))}); continue the run to retry")
                if await deliver(thread, client, actor, outbox(store, "analysis"), redact=redact):
                    store.save()
                else:
                    try:
                        scenes, references = validate_prepared(work, config)
                        break
                    except (ConfigError, OSError, ValueError, KeyError) as exc:
                        # The same session fixes its own output, a bounded number of times.
                        if actor.get("validations", 0) >= config.budget.analysis_retries:
                            raise ConfigError(f"analysis output is still invalid: {exc}") from exc
                        actor["validations"] = actor.get("validations", 0) + 1
                        thread.queue("validation", f"The host could not accept your output: {exc}\n\n"
                                     "Fix feedback.md / prepared.json / references and end your turn.", epoch)
                        store.save()
                        continue
            await asyncio.sleep(config.paseo.poll_s)
        else:
            raise TimeoutError("input analysis exceeded its time budget")
    finally:
        await client.stop()
    destination = store.root / "references"
    destination.mkdir(exist_ok=True)
    if references["status"] == "ready":
        shutil.copytree(work / "references/texts", destination / "texts")
        references["sha256"] = tree_digest(destination / "texts")
    write_json(destination / "scope.json", references)
    shutil.copyfile(work / "feedback.md", store.root / "feedback.md")
    store.data.update(scenes=scenes, references=references, materials=material_digests(work, scenes), status="prepared")
    store.save()
    wiki.regenerate()  # publish only after reference preparation, rechecking every entry
    return True


def fork_analysis(source: Store, store: Store) -> None:
    """Start authoring from another run's finished analysis; the analysis is not repeated."""
    references = source.data.get("references")
    if not references or not source.data.get("scenes"):
        raise ConfigError("the source run has no finished analysis to reuse")
    texts = source.root / "references/texts"
    if references["status"] == "ready" and tree_digest(texts) != references.get("sha256"):
        raise ConfigError("the source run's reference corpus changed; it cannot be reused")
    materials = source.analysis_workspace / "materials"
    if materials.is_dir():
        copy_tree(materials, store.analysis_workspace / "materials")
    if references["status"] == "ready":
        copy_tree(texts, store.root / "references/texts")
    write_json(store.root / "references/scope.json", references)
    shutil.copyfile(source.root / "feedback.md", store.root / "feedback.md")
    scenes = source.data["scenes"]
    if material_digests(store.analysis_workspace, scenes) != source.data["materials"]:
        raise ConfigError("the source run's analysis materials changed; they cannot be reused")
    store.data.update(scenes=scenes, references=references, materials=source.data["materials"], status="prepared",
                      forked_from={"id": source.data["id"], "out": str(source.root)})
    store.save()
