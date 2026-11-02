"""Host analysis and explicit material handoff to persistent author workspaces."""
from __future__ import annotations

import asyncio
from pathlib import Path
import re
import shutil
import time

from trajevo.config import Config, ConfigError
from trajevo.deployment import ASSETS, Deployment
from trajevo.fsutil import copy_in, file_digest, is_link, read_json, safe_relative, write_json
from trajevo.leakage import LeakageIndex
from trajevo.paseo import Paseo
from trajevo.state import Store, tree_digest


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
    from trajevo.export import private_values
    analysis_work = store.root / "work/analysis"
    selected = material_paths(analysis_work, scene)
    expected = store.data.get("materials", {}).get(scene["id"], {})
    actual = material_digests(analysis_work, [scene])[scene["id"]]
    if actual != expected:
        raise ConfigError("analysis materials changed after preparation; use a new output directory")
    feedback = store.root / "feedback.md"
    files = [feedback] + [file for _, path in selected for file in (path.rglob("*") if path.is_dir() else [path]) if file.is_file()]
    secrets = [value.encode() for value in private_values(store, config) if value]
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


def validate_prepared(work: Path, config: Config | None = None) -> tuple[list[dict], dict]:
    data = read_json(work / "prepared.json")
    references = data["references"]
    if references.get("failed_sources"):
        raise ConfigError("original task material could not be prepared; inspect analysis feedback")
    if not references.get("reason", "").strip():
        raise ConfigError("reference check requires a scope/reason")
    texts = work / "references/texts"
    if references.get("status") == "ready":
        index = LeakageIndex.from_texts_dir(texts, config.leakage.ngram if config else 8,
                                           config.leakage.min_shared_file_bytes if config else 256)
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
        expected = scene.get("expected_trajectories")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected < 0):
            raise ConfigError("scene expectations must be nonnegative integer counts")
        material_paths(work, scene)
    if not (work / "feedback.md").is_file():
        raise ConfigError("analysis did not write feedback.md")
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


async def prepare(store: Store, config: Config, deployment: Deployment) -> bool:
    if store.data.get("references"):
        reference_index(store, config)
        return True
    sources = source_paths(store.data["prompt"], Path(store.data["cwd"]))
    store.data["status"] = "analyzing"
    store.save()
    await deployment.analysis()
    work = store.root / "work/analysis"
    write_json(work / "request.json", {"prompt": store.data["prompt"], "target_trajectories": store.data["target"],
        "cwd": store.data["cwd"], "workspace": str(work), "execution": "host",
        "paths": [{"source": str(p), "read_at": str(p), "kind": "directory" if p.is_dir() else "file"}
                  for i, p in enumerate(sources)]})
    prompt = (ASSETS / "analysis.md").read_text(encoding="utf-8")
    if (store.root / "private/stop").exists():
        store.data["status"] = "stopped"
        store.save()
        return False
    async with Paseo(store, config, "analysis") as client:
        await client.start(prompt)
        limits = [value for value in (config.paseo.timeout_s,
            None if config.budget.seconds is None else max(0, config.budget.seconds - store.data.get("elapsed_s", 0)))
            if value is not None]
        deadline = time.monotonic() + min(limits) if limits else None
        try:
            await asyncio.sleep(config.paseo.poll_s)
            while deadline is None or time.monotonic() < deadline:
                if (store.root / "private/stop").exists():
                    store.data["status"] = "stopped"
                    store.save()
                    return False
                report = await client.poll()
                state = report.get("state") or {}
                if state.get("pendingPermissions"):
                    store.data["status"] = "waiting_permission"
                    store.save()
                    return False
                if state.get("status") == "error":
                    raise RuntimeError(f"analysis Agent failed: {state.get('lastError')}")
                if state.get("status") == "idle":
                    break
                await asyncio.sleep(config.paseo.poll_s)
            else:
                raise TimeoutError("input analysis exceeded its time budget")
        finally:
            await client.stop()
    scenes, references = validate_prepared(work, config)
    destination = store.root / "references"
    destination.mkdir(exist_ok=True)
    if references["status"] == "ready":
        shutil.copytree(work / "references/texts", destination / "texts")
        references["sha256"] = tree_digest(destination / "texts")
    write_json(destination / "scope.json", references)
    shutil.copyfile(work / "feedback.md", store.root / "feedback.md")
    store.data.update(scenes=scenes, references=references, materials=material_digests(work, scenes), status="prepared")
    store.save()
    return True
