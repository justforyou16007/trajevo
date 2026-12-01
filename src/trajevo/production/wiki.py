"""The project's knowledge base, shared by the desk conversations and producers of every run.

They record what they learned: the sources they read (`source:`), directions worth trying
(`idea:`), recurring problems (`problem:`) and lessons (`lesson:`), linked by typed edges. Each
record appends one event to `.trajevo/wiki/events.jsonl`; pages, the index and a short query pack
are regenerated from the events together with the runs themselves, whose outcomes the host reads
from their submissions. Operator decisions (targets, budgets) are not knowledge and are not
recorded. Every record is checked against the original tasks of the project's runs, so the wiki
never carries a source question further.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
import re
import time

from filelock import FileLock

from trajevo.core.config import Config, LeakageConfig
from trajevo.core.fsutil import append_jsonl, read_jsonl, write_text
from trajevo.core.secrets import redact
from trajevo.core.state import Layout, Store, run_dirs

WIKI = Path(".trajevo/wiki")
SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
RUN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
FIELDS = {
    "source": ("title", "location", "summary", "structure", "coverage", "caution"),
    "idea": ("title", "description", "outcome"),
    "problem": ("title", "statement", "status", "severity", "evidence"),
    "lesson": ("statement", "scope"),
}
REQUIRED = {"source": "title", "idea": "title", "problem": "title", "lesson": "statement"}
CHOICES = {"outcome": ("pending", "effective", "ineffective", "mixed"), "status": ("open", "solved"),
           "severity": ("high", "medium", "low")}
DEFAULTS = {"idea": {"outcome": "pending"}, "problem": {"status": "open", "severity": "medium"}}
# Edges analysis records; the host adds `tested_by` (idea → run) and `supports`/`invalidates`
# (run → idea) from the runs' own results.
EDGES = {"inspired_by": (("idea",), ("source",)), "addresses": (("idea", "lesson"), ("problem",)),
         "variant_of": (("idea",), ("idea",)), "reproduces": (("run",), ("problem",)), "solves": (("run",), ("problem",))}
MAX_TEXT, MAX_LINE, PACK_CHARS = 1000, 180, 2000
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


class WikiError(ValueError):
    """A record the wiki refuses, reported to whoever wrote it."""


def clean(text: object, limit: int = MAX_TEXT) -> str:
    return " ".join(str(text).split())[:limit]


def kind_of(node: str) -> str:
    return node.split(":", 1)[0]


class Wiki:
    def __init__(self, project: Path, config: Config | None = None):
        self.project = project.resolve()
        self.root = self.project / WIKI
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = FileLock(str(self.root / ".wiki.lock"), timeout=30)
        self.leakage = config.leakage if config else LeakageConfig()

    # Facts: the runs themselves

    def stores(self) -> list[Store]:
        """Every run of the project this TrajEvo can read."""
        found = []
        for root in run_dirs(self.project):
            try:
                found.append(Store(root))
            except (OSError, ValueError, KeyError):
                continue
        return found

    def run_node(self, store: Store, guard=None) -> dict:
        """What a run shows: its directions and how their tasks fared. Targets and counts are the
        operator's choices, not knowledge, and are left out."""
        data = store.data
        prepared = (store.references() or {}).get("status") in ("ready", "not_applicable")
        def text(value: str, limit: int) -> str:
            value = clean(value, limit)
            if guard:
                try:
                    guard(value)
                except WikiError:
                    return "[source task text omitted]"
            return value
        scenes = []
        submissions = store.submissions().values() if prepared else []
        for scene in store.directions() if prepared else []:
            items = [item for item in submissions if item.get("direction") == scene["id"]]
            outcome = Counter(item.get("status") for item in items)
            reasons = Counter(reason_of(item) for item in items if item.get("status") == "rejected")
            # A task accepted in several revisions is one task.
            accepted = len({item.get("task") for item in items if item.get("status") == "accepted"})
            scenes.append({"id": scene["id"], "title": text(scene.get("title", ""), 120), "idea": scene.get("idea"),
                           "accepted": accepted, "rejected": outcome["rejected"],
                           "reasons": [text(f"{reason} ×{count}", MAX_TEXT) for reason, count in reasons.most_common(3)]})
        return {"kind": "run", "slug": store.root.name, "status": data.get("status", "unknown"), "created": data.get("created_at", 0),
                "request": text(redact(store.root, data.get("prompt", "")), 300) if prepared else "[analysis pending]", "scenes": scenes}

    # Judgement: the event log

    def records(self) -> list[dict]:
        return [event for event in read_jsonl(self.root / "events.jsonl") if self._valid(event)]

    @staticmethod
    def _valid(event: dict) -> bool:
        if not isinstance(event.get("run"), str) or not RUN.fullmatch(event["run"]):
            return False
        if event.get("op") == "record":
            kind = event.get("kind")
            return (kind in FIELDS and isinstance(event.get("slug"), str) and bool(SLUG.fullmatch(event["slug"]))
                    and isinstance(event.get("fields"), dict)
                    and all(name in FIELDS[kind] and isinstance(value, str) for name, value in event["fields"].items()))
        if event.get("op") == "link":
            return event.get("type") in EDGES and all(isinstance(event.get(end), str) for end in ("from", "to"))
        return False

    def model(self, *, pending_run: str | None = None) -> tuple[dict[str, dict], list[dict]]:
        """Published knowledge, rechecked against current sources; a writer may inspect its own draft."""
        with self._lock:
            return self._model(pending_run=pending_run)

    def _model(self, *, pending_run: str | None = None, check_sources: bool = True) -> tuple[dict[str, dict], list[dict]]:
        stores = self.stores()
        # A run's analysis waits until its references are declared, so it is checked against them;
        # what the desk records outside a run (`--run desk`, the default) and what runs no longer in
        # the project recorded are published as they are.
        waiting = {store.root.name for store in stores
                   if (store.references() or {}).get("status") not in ("ready", "not_applicable")}
        events = [event for event in self.records() if event["run"] not in waiting or event["run"] == pending_run]
        guard = original_text_guard(self.project, self.leakage) if check_sources else None
        nodes: dict[str, dict] = {}
        edges: list[dict] = []
        for event in events:
            if event["op"] == "record":
                key = f"{event['kind']}:{event['slug']}"
                node = nodes.setdefault(key, {"kind": event["kind"], "slug": event["slug"], **DEFAULTS.get(event["kind"], {}),
                                              "evidence": [], "runs": []})
                for name, value in event["fields"].items():
                    if name == "evidence":
                        node["evidence"] = [*node["evidence"], clean(value)]
                    elif name not in CHOICES or value in CHOICES[name]:
                        node[name] = clean(value)
                if event.get("run") and event["run"] not in node["runs"]:
                    node["runs"].append(event["run"])
        nodes = {key: node for key, node in nodes.items() if node.get(REQUIRED[node["kind"]])}
        if guard:
            for key, node in list(nodes.items()):
                try:
                    guard(" ".join(str(node.get(name, "")) for name in FIELDS[node["kind"]]))
                except WikiError:
                    del nodes[key]  # keep the private log, but never publish contaminated knowledge
        for store in stores:
            node = self.run_node(store, guard)
            nodes[f"run:{node['slug']}"] = node
            for scene in node["scenes"]:
                idea = scene["idea"]
                if not (isinstance(idea, str) and idea in nodes and kind_of(idea) == "idea"):
                    continue
                edges.append({"type": "tested_by", "from": idea, "to": f"run:{node['slug']}", "derived": True})
                if scene["accepted"] or scene["rejected"]:
                    verdict = ("supports" if not scene["rejected"] else "invalidates" if not scene["accepted"] else "mixed")
                    edges.append({"type": verdict, "from": f"run:{node['slug']}", "to": idea, "derived": True,
                                  "evidence": f"{scene['id']}: {scene['accepted']} accepted, {scene['rejected']} rejected"})
        for event in events:
            if event["op"] == "link" and event["from"] in nodes and event["to"] in nodes:
                if guard:
                    try:
                        guard(event.get("evidence", ""))
                    except WikiError:
                        continue
                edges.append({key: event[key] for key in ("type", "from", "to", "evidence") if event.get(key)})
        for node in nodes.values():
            if node["kind"] == "idea" and node.get("outcome") == "pending":
                verdicts = {e["type"] for e in edges if e["to"] == f"idea:{node['slug']}" and e["type"] in ("supports", "invalidates", "mixed")}
                if verdicts:
                    node["result"] = ("effective" if verdicts == {"supports"} else
                                      "ineffective" if verdicts == {"invalidates"} else "mixed")
        return nodes, edges

    # Writing (host analysis only)

    def record(self, kind: str, slug: str, fields: dict, *, run: str, update: bool = False, guard=None) -> dict:
        with self._lock:
            return self._record(kind, slug, fields, run=run, update=update, guard=guard)

    def _record(self, kind: str, slug: str, fields: dict, *, run: str, update: bool, guard) -> dict:
        if kind not in FIELDS:
            raise WikiError(f"kind must be one of {', '.join(FIELDS)}")
        if not SLUG.fullmatch(slug):
            raise WikiError("slug must be lowercase letters, digits, '-' or '_' (at most 48 characters)")
        unknown = set(fields) - set(FIELDS[kind])
        if unknown:
            raise WikiError(f"{kind} has no field {', '.join(sorted(unknown))}; fields: {', '.join(FIELDS[kind])}")
        for name, value in fields.items():
            if name in CHOICES and value not in CHOICES[name]:
                raise WikiError(f"{name} must be one of {', '.join(CHOICES[name])}")
        nodes, _ = self._model(pending_run=run, check_sources=False)
        key = f"{kind}:{slug}"
        if key in nodes and not update:
            raise WikiError(f"{key} exists; pass --update to change it")
        if key not in nodes and update:
            raise WikiError(f"{key} does not exist yet; record it without --update")
        if key not in nodes and not fields.get(REQUIRED[kind]):
            raise WikiError(f"a new {kind} needs --{REQUIRED[kind]}")
        fields = {name: clean(value) for name, value in fields.items() if str(value).strip()}
        (guard or original_text_guard(self.project, self.leakage))(" ".join(fields.values()))
        event = {"ts": time.time(), "op": "record", "kind": kind, "slug": slug, "fields": fields, "run": run}
        append_jsonl(self.root / "events.jsonl", [event])
        self.regenerate()
        return event

    def link(self, source: str, target: str, edge: str, *, run: str, evidence: str = "", guard=None) -> dict:
        with self._lock:
            return self._link(source, target, edge, run=run, evidence=evidence, guard=guard)

    def _link(self, source: str, target: str, edge: str, *, run: str, evidence: str, guard) -> dict:
        if edge not in EDGES:
            raise WikiError(f"edge type must be one of {', '.join(EDGES)}")
        nodes, _ = self._model(pending_run=run, check_sources=False)
        for node in (source, target):
            if node not in nodes:
                raise WikiError(f"unknown node {node}")
        starts, ends = EDGES[edge]
        if kind_of(source) not in starts or kind_of(target) not in ends:
            fits = [name for name, (a, b) in EDGES.items() if kind_of(source) in a and kind_of(target) in b]
            raise WikiError(f"{edge} links {'/'.join(starts)} to {'/'.join(ends)}"
                            + (f"; {kind_of(source)} → {kind_of(target)} use: {', '.join(fits)}" if fits else ""))
        evidence = clean(evidence)
        if evidence:
            (guard or original_text_guard(self.project, self.leakage))(evidence)
        event = {"ts": time.time(), "op": "link", "type": edge, "from": source, "to": target, "run": run,
                 **({"evidence": evidence} if evidence else {})}
        append_jsonl(self.root / "events.jsonl", [event])
        self.regenerate()
        return event

    # Reading

    def page(self, key: str, nodes: dict, edges: list) -> str:
        node = nodes[key]
        title = node.get("title") or node.get("statement") or node["slug"]
        lines = [f"# {key} — {clean(title, 200)}", ""]
        if node["kind"] == "run":
            lines += [f"- status: {node['status']}", f"- request: {node['request']}", ""]
            for scene in node["scenes"]:
                lines.append(f"- scene {scene['id']} {scene['title']}" + (f" ({scene['idea']})" if scene["idea"] else "")
                             + f": {scene['accepted']} accepted, {scene['rejected']} rejected"
                             + (f"; rejected for {', '.join(scene['reasons'])}" if scene["reasons"] else ""))
        else:
            for name in FIELDS[node["kind"]]:
                if name not in ("title", "evidence") and node.get(name):
                    lines.append(f"- {name}: {node[name]}")
            if node.get("result"):
                lines.append(f"- result from runs: {node['result']}")
            lines += [f"- evidence: {item}" for item in node.get("evidence", [])]
            if node.get("runs"):
                lines.append(f"- recorded by: {', '.join('run:' + run for run in node['runs'])}")
        connections = [f"- → {e['type']} {e['to']}" + (f" ({e['evidence']})" if e.get("evidence") else "") for e in edges if e["from"] == key]
        connections += [f"- ← {e['type']} {e['from']}" + (f" ({e['evidence']})" if e.get("evidence") else "") for e in edges if e["to"] == key]
        if connections:
            lines += ["", "## Connections", "", *connections]
        return "\n".join(lines) + "\n"

    def pack(self, limit: int = PACK_CHARS, *, pending_run: str | None = None) -> str:
        """Deterministic digest to read before planning; whole lines are dropped from the end. With
        `pending_run`, that run's analysis also sees its own unpublished drafts."""
        nodes, edges = self.model(pending_run=pending_run)
        return self._pack(nodes, edges, limit)

    def _pack(self, nodes: dict, edges: list, limit: int = PACK_CHARS) -> str:
        def of(kind: str) -> list[dict]:
            return sorted((n for n in nodes.values() if n["kind"] == kind), key=lambda n: n["slug"])

        def outcome(idea: dict) -> str:
            return idea.get("outcome") if idea.get("outcome") != "pending" else idea.get("result", "pending")
        problems = [p for p in of("problem") if p.get("status") == "open"]
        problems.sort(key=lambda p: (SEVERITY_ORDER.get(p.get("severity", "medium"), 1), p["slug"]))
        ideas, runs = of("idea"), sorted(of("run"), key=lambda r: -r["created"])
        lines = [f"{len(problems)} open problems · {sum(outcome(i) == 'effective' for i in ideas)} effective and "
                 f"{sum(outcome(i) == 'ineffective' for i in ideas)} ineffective ideas · {len(of('source'))} sources · {len(runs)} runs"]
        for problem in problems:
            key = f"problem:{problem['slug']}"
            marks = []
            for edge in edges:
                if edge["to"] == key and edge["type"] == "addresses" and kind_of(edge["from"]) == "idea":
                    idea = nodes[edge["from"]]
                    marks.append({"effective": "✔", "ineffective": "✘"}.get(outcome(idea), "?") + " " + edge["from"])
                elif edge["to"] == key and edge["type"] in ("solves", "reproduces"):
                    marks.append(("✔ " if edge["type"] == "solves" else "✘ ") + edge["from"])
            lines.append(clean(f"- {key} [{problem.get('severity')}] {problem['title']}" + (" " + " ".join(marks) if marks else ""), MAX_LINE))
        lines += [clean(f"- source:{s['slug']} {s['title']}" + (f" — {s['summary']}" if s.get("summary") else ""), MAX_LINE) for s in of("source")]
        for run in runs:
            accepted = sum(s["accepted"] for s in run["scenes"])
            rejected = sum(s["rejected"] for s in run["scenes"])
            reasons = Counter(reason.rsplit(" ×", 1)[0] for s in run["scenes"] for reason in s["reasons"])
            lines.append(clean(f"- run:{run['slug']} {run['status']}, {len(run['scenes'])} directions, tasks {accepted} accepted / {rejected} rejected"
                               + (f"; mostly {', '.join(r for r, _ in reasons.most_common(2))}" if reasons else ""), MAX_LINE))
        lines += [clean(f"- avoid idea:{i['slug']} {i['title']}", MAX_LINE) for i in ideas if outcome(i) == "ineffective"]
        lines += [clean(f"- lesson:{n['slug']} {n['statement']}", MAX_LINE) for n in of("lesson")]
        kept, size = [], 0
        for index, line in enumerate(lines):
            if size + len(line) + 1 > limit - 40:
                kept.append(f"(+{len(lines) - index} more; see index.md)")
                break
            kept.append(line)
            size += len(line) + 1
        return "\n".join(kept)

    def regenerate(self) -> str:
        """Rewrite every page, the index and the query pack from the log and the runs."""
        with self._lock:
            return self._regenerate()

    def _regenerate(self) -> str:
        nodes, edges = self._model()
        pages = self.root / "pages"
        retained = set()
        for key in nodes:
            path = pages / kind_of(key) / f"{key.split(':', 1)[1]}.md"
            write_text(path, self.page(key, nodes, edges))
            retained.add(path)
        for path in pages.glob("*/*.md"):
            if path not in retained:
                path.unlink()  # remove entries quarantined by the current source checks
        index = ["# Analysis knowledge base", "", "Generated from events.jsonl and the runs; record through `trajevo wiki`.", ""]
        for kind in ("problem", "source", "idea", "lesson", "run"):
            items = sorted(key for key in nodes if kind_of(key) == kind)
            if items:
                index += [f"## {kind}", "", *[f"- [{key}](pages/{kind}/{key.split(':', 1)[1]}.md)" for key in items], ""]
        write_text(self.root / "index.md", "\n".join(index))
        pack = self._pack(nodes, edges)
        write_text(self.root / "query_pack.md", pack + "\n")
        return pack


# Indexes of the project's original texts, by the files they were built from: a rebuild or a record
# reuses the index until a corpus changes, so the desk's tools answer within their time limit.
_INDEXES: dict[tuple, object] = {}


def reason_of(item: dict) -> str:
    """Why a rejected submission was rejected, in a few words."""
    if not (item.get("check") or {}).get("passed", True):
        return "copy check"
    if not (item.get("siblings") or {}).get("passed", True):
        return "repeats an accepted task"
    review = item.get("review") or {}
    if review.get("graded") and not review.get("passed"):
        return "review: " + ", ".join(entry["criterion"] for entry in review.get("failed", []))
    if item.get("oracle") and not item["oracle"].get("passed"):
        return "reference failed"
    if (item.get("nop") or {}).get("passed"):
        return "doing nothing passed"
    return "solver failed"


def original_text_guard(project: Path, config: Config | LeakageConfig) -> Callable[[str], None]:
    """Refuses wiki text that copies an original task of any run in the project, so the wiki can be
    read by later analyses and the desk without carrying source questions further. Runs share their
    texts (a fork, the library's copy), so each text is indexed once; the index is kept on disk until
    a corpus changes, and each verdict once per process."""
    import hashlib
    from trajevo.evaluation.leakage import LeakageIndex
    from trajevo.production.references import _cached, _publish
    cfg = config.leakage if isinstance(config, Config) else config
    files = []
    # Every run's originals, and those the library keeps of runs since removed.
    corpora = [(run.name, Layout(run).reference_texts) for run in run_dirs(project)]
    corpora += [(f"library-{shelf.name}", shelf / "texts") for shelf in sorted((project / ".trajevo/library/references").glob("*"))]
    for name, texts in corpora:
        if texts.is_dir():
            files += [(f"{name}/{p.relative_to(texts).as_posix()}", p) for p in sorted(texts.rglob("*.txt"))]
    stamp = repr((cfg.ngram, [(name, p.stat().st_size, p.stat().st_mtime_ns) for name, p in files]))
    key = (str(project.resolve()), stamp)
    found = _INDEXES.get(key)
    if found is None:
        cache = project / ".trajevo/wiki" / f".originals-{hashlib.sha256(stamp.encode()).hexdigest()[:16]}.pickle"
        index = _cached(cache)
        if index is None:
            unique: dict[str, str] = {}
            for name, path in files:
                unique.setdefault(path.read_text(encoding="utf-8", errors="replace"), name)  # one copy of each text
            index = LeakageIndex.build([(name, text) for text, name in unique.items()], cfg.ngram)
            cache.parent.mkdir(parents=True, exist_ok=True)
            for stale in cache.parent.glob(".originals-*.pickle"):
                stale.unlink(missing_ok=True)
            _publish(cache, index)
        _INDEXES.clear()  # only the current corpus is worth keeping
        found = _INDEXES[key] = (index, {})
    index, verdicts = found

    def guard(text: str) -> None:
        if text not in verdicts:
            score, name = index.closest(text)
            copied = index.copied_span(text) or score > cfg.max_containment
            verdicts[text] = (name or "a reference text") if copied else None
        if verdicts[text] is not None:
            raise WikiError(f"the text copies original task material ({verdicts[text]}); "
                            "describe the finding in your own abstract terms")
    return guard
