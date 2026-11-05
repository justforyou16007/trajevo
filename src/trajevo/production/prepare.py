"""Host analysis, the scene plan the desk agrees with the operator, and the handoff to authors.

Analysis produces findings only: what it read (`inputs`), a fixed-section feedback.md, the private
reference corpus and wiki records. The desk reviews them, plans the scenes with the operator
(`plan_scenes`) and names, per scene, which of the operator's local files the author may collect
from; authors collect and curate their own materials."""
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
from trajevo.core.fsutil import copy_in, copy_tree, file_digest, read_json, write_inside, write_json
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


# How a scene's tasks are judged: by the agent's final answer, by what it printed, by files it
# delivers, by the state it leaves in a service, or in a conversation with a simulated user.
FORMS = ("final_answer", "terminal_output", "files", "service_state", "simulated_user")
# feedback.md sections, in order. The headings are fixed; the text may be in any language.
FEEDBACK_SECTIONS = ("Scope", "Structure", "Distribution", "Interaction and grading", "Capabilities",
                     "Failure evidence", "Cautions")
SCENE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


def digest(path: Path) -> str:
    return tree_digest(path) if path.is_dir() else file_digest(path)


def local_sources(scene: dict) -> list[Path]:
    """The operator's local files a scene's author may collect from."""
    return [Path(item["path"]) for item in scene.get("sources", []) if item.get("kind") == "file"]


def handoff_author(store: Store, config: Config, scene: dict, actor: dict) -> None:
    """Give an author feedback.md and, unchanged, the local files its scene may collect from
    (`sources/`). The author selects and curates its own materials from them."""
    if actor.get("handoff_complete"):
        return
    paths = local_sources(scene)
    expected = store.data.get("source_digests", {}).get(scene["id"], {})
    if {str(path): digest(path) for path in paths if path.exists()} != expected:
        raise ConfigError("a source file changed after the scenes were planned; plan the scenes again")
    feedback = store.root / "feedback.md"
    files = [feedback] + [file for path in paths for file in (path.rglob("*") if path.is_dir() else [path]) if file.is_file()]
    secrets = [value.encode() for value in run_secrets(store.root, config)]
    for file in files:
        if any(secret in file.read_bytes() for secret in secrets):
            raise ConfigError("the author handoff contains an execution credential")
    destination = Path(actor["workspace"])
    for path in paths:
        copy_in(path, destination / "sources" / path.name)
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


def within(path: Path, roots: list[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def validate_prepared(work: Path, config: Config | None = None, allowed: list[Path] | None = None) -> tuple[list[dict], dict]:
    """The analysis's fixed output: the inputs it read, the reference scope, and a feedback.md
    with the fixed sections. Scenes are planned later, by the desk with the operator."""
    data = read_json(work / "prepared.json")
    if "scenes" in data:
        raise ConfigError("analysis reports findings only; remove scenes from prepared.json: the desk plans them with the operator")
    inputs = data.get("inputs")
    if not isinstance(inputs, list) or not inputs:
        raise ConfigError('prepared.json needs inputs: every file or link you read, as {"path" or "url", "role": "reference" or "material"}')
    for item in inputs:
        if not isinstance(item, dict) or item.get("role") not in ("reference", "material") or not (
                isinstance(item.get("path"), str) or isinstance(item.get("url"), str)):
            raise ConfigError('each input is {"path": "<local path>" or "url": "<link>", "role": "reference" or "material"}')
        if isinstance(item.get("path"), str):
            path = Path(item["path"]).expanduser().resolve()
            if not path.exists():
                raise ConfigError(f"input does not exist: {item['path']}")
            if allowed is not None and not within(path, allowed):
                raise ConfigError(f"{item['path']} is outside what the request names; read only the inputs the request gives")
            item["path"] = str(path)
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
    if not (work / "feedback.md").is_file():
        raise ConfigError("analysis did not write feedback.md")
    feedback = (work / "feedback.md").read_text(encoding="utf-8")
    headings = [line[3:].strip() for line in feedback.splitlines() if line.startswith("## ")]
    if headings != list(FEEDBACK_SECTIONS):
        raise ConfigError("feedback.md needs exactly these ## sections, in order: " + ", ".join(FEEDBACK_SECTIONS))
    if index is not None:
        _check_author_guidance(index, feedback, [], cfg)
    return inputs, references


def validate_scenes(store: Store, config: Config, scenes: object) -> list[dict]:
    """A scene plan the desk agreed with the operator: what the authors get, checked before it is
    stored. Local sources must be inputs the analysis classified as business material."""
    if not isinstance(scenes, list) or not scenes:
        raise ConfigError("scenes must be a non-empty list")
    materials = [Path(item["path"]) for item in store.data.get("inputs", []) if item.get("role") == "material" and item.get("path")]
    plan, ids = [], set()
    for scene in scenes:
        if not isinstance(scene, dict):
            raise ConfigError("each scene is an object")
        name = scene.get("id")
        if not isinstance(name, str) or not SCENE_ID.fullmatch(name) or name in ids:
            raise ConfigError("scene IDs must be distinct, short lowercase ASCII names")
        ids.add(name)
        title, prompt, form = scene.get("title"), scene.get("prompt"), scene.get("form")
        if not isinstance(title, str) or not title.strip() or not isinstance(prompt, str) or not prompt.strip():
            raise ConfigError(f"{name}: a scene needs a title and self-contained guidance for its author")
        if form not in FORMS:
            raise ConfigError(f"{name}: form must be one of {', '.join(FORMS)}")
        expected = scene.get("expected_trajectories")
        if expected is not None and (isinstance(expected, bool) or not isinstance(expected, int) or expected < 0):
            raise ConfigError(f"{name}: expected_trajectories is a nonnegative integer")
        sources = []
        for item in scene.get("sources") or []:
            kind = item.get("kind") if isinstance(item, dict) else None
            if kind == "file" and isinstance(item.get("path"), str):
                path = Path(item["path"]).expanduser().resolve()
                if not within(path, materials):
                    raise ConfigError(f"{name}: {item['path']} is not an input the analysis classified as material")
                if not path.exists():
                    raise ConfigError(f"{name}: {item['path']} does not exist")
                sources.append({"kind": "file", "path": str(path)})
            elif kind == "link" and isinstance(item.get("url"), str) and re.match(r"https?://", item["url"]):
                sources.append({"kind": "link", "url": item["url"]})
            elif kind == "public" and isinstance(item.get("description"), str) and item["description"].strip():
                sources.append({"kind": "public", "description": item["description"].strip()})
            else:
                raise ConfigError(f'{name}: a source is {{"kind": "file", "path"}}, {{"kind": "link", "url"}} or {{"kind": "public", "description"}}')
        plan.append({"id": name, "title": title.strip(), "prompt": prompt.strip(), "form": form,
                     "expected_trajectories": expected, "sources": sources})
    index = reference_index(store, config)
    if index.names:
        _check_author_guidance(index, (store.root / "feedback.md").read_text(encoding="utf-8"), plan, config.leakage)
    return plan


def plan_scenes(store: Store, config: Config, scenes: object) -> list[dict]:
    """Store the desk's scene plan for an analysed run; it can be replaced until production starts.
    Each scene becomes an idea in the project wiki, so later runs see how it fared."""
    plan = validate_scenes(store, config, scenes)
    wiki = Wiki(project_of(store), config)
    for scene in plan:
        slug = re.sub(r"[^a-z0-9_-]", "-", f"{store.root.name}-{scene['id']}".lower())[:48].strip("-")
        update = f"idea:{slug}" in wiki.model(pending_run=store.root.name)[0]
        wiki.record("idea", slug, {"title": scene["title"], "description": f"{scene['form']}: {scene['prompt']}"[:900]},
                    run=store.root.name, update=update)
        scene["idea"] = f"idea:{slug}"
    store.data.update(scenes=plan, status="prepared",
                      source_digests={scene["id"]: {str(path): digest(path) for path in local_sources(scene)} for scene in plan})
    store.save()
    return plan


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


ANALYSIS_BRIEF = ("Your role is in CLAUDE.md / AGENTS.md in this workspace. Read request.json, analyse only the "
                  "inputs it names, and write feedback.md, prepared.json and any applicable reference texts.")


async def prepare(store: Store, config: Config, deployment: Deployment) -> bool:
    if store.data.get("references"):
        index = reference_index(store, config)
        if index.names:
            _check_author_guidance(index, (store.root / "feedback.md").read_text(encoding="utf-8"),
                                   store.data["scenes"], config.leakage)
        Wiki(project_of(store), config).regenerate()
        return True
    allowed = source_paths(store.data["prompt"], Path(store.data["cwd"]))
    sources = allowed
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
                        inputs, references = validate_prepared(work, config, allowed)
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
    if (destination / "texts").exists():  # a revised analysis replaces its earlier corpus
        shutil.rmtree(destination / "texts")
    if references["status"] == "ready":
        shutil.copytree(work / "references/texts", destination / "texts")
        references["sha256"] = tree_digest(destination / "texts")
    write_json(destination / "scope.json", references)
    shutil.copyfile(work / "feedback.md", store.root / "feedback.md")
    store.data.update(inputs=inputs, references=references, scenes=[], status="analyzed")
    store.save()
    wiki.regenerate()  # publish only after reference preparation, rechecking every entry
    return True


def fork_analysis(source: Store, store: Store) -> None:
    """Start from another run's finished analysis, and its scene plan when it has one; the
    analysis is not repeated."""
    references = source.data.get("references")
    if not references or "inputs" not in source.data:
        raise ConfigError("the source run has no finished analysis this version can reuse")
    texts = source.root / "references/texts"
    if references["status"] == "ready" and tree_digest(texts) != references.get("sha256"):
        raise ConfigError("the source run's reference corpus changed; it cannot be reused")
    if references["status"] == "ready":
        copy_tree(texts, store.root / "references/texts")
    write_json(store.root / "references/scope.json", references)
    shutil.copyfile(source.root / "feedback.md", store.root / "feedback.md")
    scenes = source.data.get("scenes") or []
    store.data.update(inputs=source.data["inputs"], references=references, scenes=scenes,
                      source_digests=source.data.get("source_digests", {}), status="prepared" if scenes else "analyzed",
                      forked_from={"id": source.data["id"], "out": str(source.root)})
    store.save()
