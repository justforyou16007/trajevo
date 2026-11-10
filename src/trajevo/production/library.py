"""The project's library: what earlier runs made that a later run can start from, kept in
`.trajevo/library/` beside the wiki, which keeps what they learned.

    references/<sha16>/      a reference corpus: its original-task texts (`texts/`), the desk's
                             analyses of the material (`analyses/<run>.md`) and the directions each
                             run planned on it with how they fared (`plans/<run>.json`)
    worlds/<run>--<direction>/  a direction's world as its newest accepted task ran on it, with the
                             direction's summary.md and notes.md
    tasks/<key>/             an accepted task (`task/`) with its report and solver transcript
    environments/<digest16>/, bases/<digest12>/   the frozen harness environments and Harbor base
                             contexts the worlds and tasks use, each kept once

Every item has an `item.json`: its id (`references:…`, `world:…`, `task:…`), the run and direction
it came from, its track, its `format` (FORMAT for runs made with the current task layout, lower for
older ones), the TrajEvo version, its status (ready or retired) and the desk's note. The host adds a
run's items when the run ends (`trajevo library add <run>` for any other run); the desk notes and
retires them; nothing is deleted. A new run starts from it: the reference texts and the analyses as
they are, a direction's world (`world` in its direction), accepted tasks as seed parents (`seeds`).
Adopt assignments bring a seed up to date and hand it in again: it passes the new run's checks in
full and is a parent to derive from, never counted among the run's tasks."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import time

from filelock import FileLock

from trajevo import __version__
from trajevo.core.config import ConfigError
from trajevo.core.fsutil import copy_tree, read_json, write_json
from trajevo.core.state import SCHEMA, Store

LIBRARY = Path(".trajevo/library")
KINDS = {"references": "references", "world": "worlds", "task": "tasks"}
# The task and environment layout an item was made with. Raise it when a change of TrajEvo means
# earlier tasks or environments must be brought up to date, and say what changed.
FORMAT = 1
FORMAT_CHANGES = {
    0: "made before TrajEvo 2.2 (run format 5 or 6): its task and environment layout may differ from what the "
       "harness-task and harbor-task skills describe now; compare them and bring it up to date",
}


def project_of(store: Store) -> Path:
    """The project a run belongs to: runs live in `<project>/runs/` (or `<project>/runs/_archive/`)."""
    parent = store.root.parent
    return parent.parent.parent if parent.name == "_archive" else parent.parent


def format_of(schema: int) -> int:
    return FORMAT if schema >= SCHEMA else 0


def outdated(item: dict) -> str | None:
    """What an item made with an older layout needs, or None when it is current."""
    if item.get("format", 0) >= FORMAT:
        return None
    return "; ".join(FORMAT_CHANGES.get(number, f"format {number}") for number in range(item.get("format", 0), FORMAT))


class Library:
    def __init__(self, project: Path):
        self.root = project.resolve() / LIBRARY

    def _lock(self) -> FileLock:
        """Held while the library is written; reading needs no lock, nor a library at all."""
        self.root.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.root / ".library.lock"), timeout=120)

    # Reading

    def path(self, ident: str) -> Path:
        kind, _, name = ident.partition(":")
        if kind not in KINDS or not name or "/" in name or "\\" in name or name.startswith("."):
            raise ConfigError(f"a library id is references:<name>, world:<name> or task:<name>, not {ident!r}")
        return self.root / KINDS[kind] / name

    def item(self, ident: str) -> dict:
        path = self.path(ident) / "item.json"
        if not path.is_file():
            raise ConfigError(f"the library has no {ident}; `trajevo library` lists what it has")
        return read_json(path)

    def usable(self, ident: str) -> dict:
        """An item a run may start from: present, not retired, and with what it needs in the library."""
        item = self.item(ident)
        if item.get("status") == "retired":
            raise ConfigError(f"{ident} is retired ({item.get('retired_reason', '')}); choose another item")
        if item["kind"] in ("world", "task") and item["track"] == "harness":
            if not (self.root / "environments" / (item.get("environment") or "")[:16]).is_dir():
                raise ConfigError(f"the environment of {ident} is missing from the library")
        for record in [*item.get("base_records", []), *([{"digest": item["base"]}] if item.get("base") else [])]:
            if not (self.root / "bases" / record["digest"][:12]).is_dir():
                raise ConfigError(f"the base image context of {ident} is missing from the library")
        return item

    def items(self, kind: str | None = None, retired: bool = False) -> list[dict]:
        found = []
        for name in ([KINDS[kind]] if kind else KINDS.values()):
            for path in sorted((self.root / name).glob("*/item.json")):
                try:
                    item = read_json(path)
                except (OSError, ValueError):
                    continue
                if retired or item.get("status") != "retired":
                    found.append(item)
        return sorted(found, key=lambda item: (item["kind"], -item.get("added_at", 0), item["id"]))

    def listing(self, retired: bool = False) -> list[dict]:
        """What the desk reads before planning: every item in a line, newest first."""
        rows = []
        for item in self.items(retired=retired):
            row = {"id": item["id"], "run": item.get("run")}
            if item["kind"] == "references":
                row.update(texts=item.get("count"), runs=item.get("runs"), reason=item.get("reason"))
            elif item["kind"] == "world":
                row.update(track=item.get("track"), direction=item.get("title"), accepted_tasks=item.get("accepted"))
            else:
                row.update(track=item.get("track"), direction=item.get("direction"), depth=item.get("depth"),
                           solver_tool_calls=item.get("solver_tool_calls"), request=item.get("request"))
            if problem := outdated(item):
                row["outdated"] = problem
            for field in ("note", "status"):
                if item.get(field) and (field != "status" or item[field] != "ready"):
                    row[field] = item[field]
            rows.append(row)
        return rows

    def show(self, ident: str) -> dict:
        item = self.item(ident)
        where = self.path(ident)
        files = sorted(path.relative_to(where).as_posix() for path in where.rglob("*") if path.is_file())
        return {**item, "path": str(where), "files": files[:200], **({"outdated": outdated(item)} if outdated(item) else {})}

    # The desk's upkeep

    def note(self, ident: str, text: str) -> dict:
        return self._change(ident, note=" ".join(text.split())[:2000])

    def retire(self, ident: str, reason: str) -> dict:
        if not reason.strip():
            raise ConfigError("say why the item is retired")
        return self._change(ident, status="retired", retired_reason=" ".join(reason.split())[:500], retired_at=time.time())

    def _change(self, ident: str, **changes) -> dict:
        with self._lock():
            item = {**self.item(ident), **changes}
            write_json(self.path(ident) / "item.json", item)
            return item

    # Adding a run

    def add(self, run: Path) -> dict:
        """Add what a run made: its reference corpus, the worlds its directions ran on and its
        accepted tasks, each once. A run of an older format is added with its format, so a later
        run knows it needs bringing up to date."""
        store = Store(run, any_schema=True)
        with self._lock():
            added: Counter = Counter()
            accepted = accepted_tasks(store)
            self._add_references(store, accepted, added)
            for key, item in accepted:
                self._add_task(store, key, item, added)
            self._add_worlds(store, accepted, added)
            return {"run": store.root.name, "added": dict(added), "library": str(self.root)}

    def _stamp(self, store: Store, kind: str, ident: str, **fields) -> dict:
        return {"kind": kind, "id": ident, "run": store.root.name, "format": format_of(store.data.get("schema_version", 0)),
                "version": __version__, "status": "ready", "added_at": time.time(), **fields}

    def _add_references(self, store: Store, accepted: list[tuple[str, dict]], added: Counter) -> None:
        scope = store.references() or {}
        texts = store.root / "references/texts"
        if scope.get("status") != "ready" or not scope.get("sha256") or not texts.is_dir():
            return
        ident = f"references:{scope['sha256'][:16]}"
        where = self.path(ident)
        if (where / "item.json").is_file():
            item = read_json(where / "item.json")
        else:
            copy_tree(texts, where / "texts")
            item = self._stamp(store, "references", ident, sha256=scope["sha256"], count=scope.get("count"),
                               reason=scope.get("reason"), inputs=store.data.get("inputs", []), runs=[])
            added["references"] += 1
        item["runs"] = sorted({*item.get("runs", []), store.root.name})
        analysis = store.root / "references/analysis.md"
        if analysis.is_file():
            (where / "analyses").mkdir(parents=True, exist_ok=True)
            (where / "analyses" / f"{store.root.name}.md").write_bytes(analysis.read_bytes())
        outcome = Counter(item_["direction"] for _, item_ in accepted)
        submissions = store.submissions().values()
        plan = [{**direction, "accepted": outcome[direction["id"]],
                 "rejected": sum(sub.get("direction") == direction["id"] and sub.get("status") == "rejected" for sub in submissions)}
                for direction in store.directions()]
        if plan:
            write_json(where / "plans" / f"{store.root.name}.json", {"prompt": store.data.get("prompt"), "directions": plan})
        write_json(where / "item.json", item)

    def _environment(self, store: Store, digest: str | None) -> None:
        if digest and not (self.root / "environments" / digest[:16]).exists():
            source = store.root / "environments" / digest[:16]
            if source.is_dir():
                copy_tree(source, self.root / "environments" / digest[:16])

    def _base(self, store: Store, record: dict) -> None:
        name = record["digest"][:12]
        if not (self.root / "bases" / name).exists() and (store.root / "bases" / name).is_dir():
            copy_tree(store.root / "bases" / name, self.root / "bases" / name)

    def _add_task(self, store: Store, key: str, item: dict, added: Counter) -> None:
        ident = f"task:{key}"
        where = self.path(ident)
        if (where / "item.json").is_file() or not (store.root / "tasks" / key).is_dir():
            return
        copy_tree(store.root / "tasks" / key, where / "task")
        for name in ("report.json", "solver-001.md"):
            evidence = store.root / "evaluations" / key / name
            if evidence.is_file():
                (where / name).write_bytes(evidence.read_bytes())
        self._environment(store, item.get("environment"))
        used = run_bases(store, where / "task")
        for record in used:
            self._base(store, record)
        from trajevo.production.assignments import first_line, lineage
        work = store.assignments()
        made_by = work.get(item.get("assignment") or "", {})
        root, depth = lineage(store, key, work)
        attempts = item.get("attempts") or [{}]
        mode = ""
        if (where / "task/task.json").is_file():
            mode = read_json(where / "task/task.json").get("mode", "")
        write_json(where / "item.json", self._stamp(
            store, "task", ident, direction=item["direction"], task=item["task"], track=item["track"], mode=mode,
            environment=item.get("environment"),
            base_records=[{key_: record[key_] for key_ in ("digest", "tag", "direction")} for record in used],
            made_by=made_by.get("kind"), parent=f"task:{made_by['parent']}" if made_by.get("parent") else None,
            seed=made_by.get("seed"), root=f"task:{root}", depth=depth,
            solver_tool_calls=attempts[0].get("agent_tool_calls"), request=first_line(where / "task")))
        added["tasks"] += 1

    def _add_worlds(self, store: Store, accepted: list[tuple[str, dict]], added: Counter) -> None:
        from trajevo.production.assignments import bases
        directions = {direction["id"]: direction for direction in store.directions()}
        newest: dict[str, tuple[str, dict]] = {}
        for key, item in accepted:  # oldest first: the last one is the newest world that worked
            newest[item["direction"]] = (key, item)
        for name, (key, item) in newest.items():
            ident = f"world:{store.root.name}--{name}"
            where = self.path(ident)
            direction = directions.get(name, {"id": name})
            fields = {"direction": name, "title": direction.get("title", name), "brief": direction.get("brief"),
                      "track": item["track"], "accepted": sum(other["direction"] == name for _, other in accepted),
                      "tasks": [f"task:{other_key}" for other_key, other in accepted if other["direction"] == name]}
            if item["track"] == "harness":
                fields["environment"] = item.get("environment")
                self._environment(store, item.get("environment"))
            else:
                records = run_bases(store, store.root / "tasks" / key) or bases(store, name)[-1:]
                if not records:
                    continue
                fields.update(base=records[-1]["digest"], tag=records[-1]["tag"])
                self._base(store, records[-1])
            for file in ("summary.md", "notes.md"):
                source = store.workspace(name) / file
                if source.is_file():
                    where.mkdir(parents=True, exist_ok=True)
                    (where / file).write_bytes(source.read_bytes())
            known = where / "item.json"
            previous = read_json(known) if known.is_file() else None
            if previous is None:
                added["worlds"] += 1
            write_json(known, {**self._stamp(store, "world", ident, **fields),
                               **({key_: previous[key_] for key_ in ("note", "status", "added_at", "retired_reason")
                                   if key_ in previous} if previous else {})})

    def add_world(self, source: Path, name: str, note: str = "") -> dict:
        """Add a harness environment made outside a run (an older TrajEvo's environment library, a
        hand-made one) as `world:<name>`, of the format before 2.2: a build assignment that starts
        from it brings it up to date."""
        from trajevo.core.state import freeze
        source = source.resolve()
        if not (source / "environment.json").is_file():
            raise ConfigError(f"{source} is not a harness environment (no environment.json)")
        ident = f"world:{name}"
        where = self.path(ident)
        with self._lock():
            if (where / "item.json").is_file():
                return {"added": {}, "id": ident}
            digest, _ = freeze(source, self.root / "environments", lambda content: content[:16])
            for file in ("README.md", "summary.md", "notes.md"):
                if (source / file).is_file():
                    where.mkdir(parents=True, exist_ok=True)
                    (where / file).write_bytes((source / file).read_bytes())
            write_json(where / "item.json", {
                "kind": "world", "id": ident, "run": None, "format": 0, "version": __version__, "status": "ready",
                "added_at": time.time(), "direction": name, "title": name, "track": "harness", "environment": digest,
                "accepted": 0, "tasks": [], "source": str(source), **({"note": note} if note else {})})
            return {"added": {"worlds": 1}, "id": ident}

    # Starting a run from it

    def use_world(self, store: Store, direction: str, ident: str) -> str:
        """Put a library world into a direction that has none yet: its environment or base image
        context, and its summary and notes, which the run's builders read and extend. `usable` has
        checked that everything it copies is in the library."""
        item = self.usable(ident)
        if item["kind"] != "world":
            raise ConfigError(f"{ident} is not a world")
        shared = store.workspace(direction)
        if (shared / "environment/environment.json").is_file() or (shared / "base").is_dir():
            return f"{direction} has a world of its own; {ident} was not copied in"
        if item["track"] == "harness":
            copy_tree(self.root / "environments" / item["environment"][:16], shared / "environment")
        else:
            self.bring_base(store, item["base"], item["tag"], direction)
            copy_tree(self.root / "bases" / item["base"][:12], shared / "base")
        for file in ("summary.md", "notes.md"):
            source = self.path(ident) / file
            if source.is_file() and not (shared / file).exists():
                (shared / file).write_bytes(source.read_bytes())
        return f"{direction} starts from {ident}"

    def bring_base(self, store: Store, digest: str, tag: str, direction: str) -> None:
        """A library base image context in the run's `bases/`, under its own tag, so its tasks are
        built on an approved image (the image itself is built again when missing)."""
        name = digest[:12]
        source = self.root / "bases" / name
        if not source.is_dir():
            raise ConfigError(f"the base image context {name} is missing from the library")
        if not (store.root / "bases" / name).exists():
            copy_tree(source, store.root / "bases" / name)
        record = store.root / "bases" / f"{name}-{direction}.json"
        if not record.exists():
            write_json(record, {"tag": tag, "direction": direction, "digest": digest, "library": True, "built_at": time.time()})

    def adopt(self, store: Store, assignment: dict, work: Path) -> str:
        """An adopt assignment's workspace: a copy of its seed task under its own name, the
        environment it ran on (harness, the assignment's own to bring up to date) or its base image
        contexts (Harbor), and its earlier report and transcript in `earlier/`."""
        ident = assignment["seed"]
        item, where = self.item(ident), self.path(ident)
        target = work / "tasks" / item["task"]
        if not target.exists():
            copy_tree(where / "task", target)
        if item["track"] == "harness" and not (work / "environment").exists():
            source = self.root / "environments" / (item.get("environment") or "")[:16]
            if not source.is_dir():
                raise ConfigError(f"the environment of {ident} is missing from the library")
            copy_tree(source, work / "environment")
        for record in item.get("base_records", []):
            self.bring_base(store, record["digest"], record["tag"], assignment["direction"])
        (work / "earlier").mkdir(exist_ok=True)
        for name in ("report.json", "solver-001.md"):
            if (where / name).is_file() and not (work / "earlier" / name).exists():
                (work / "earlier" / name).write_bytes((where / name).read_bytes())
        return item["task"]


def accepted_tasks(store: Store) -> list[tuple[str, dict]]:
    """A run's accepted tasks, oldest first: for a run of the current format, those the ledger
    counts; for an older one, those its submissions call accepted."""
    if store.data.get("schema_version") == SCHEMA:
        from trajevo.production.assignments import pool
        members = [member for items in pool(store).values() for member in items]
    else:
        members = [(key, item) for key, item in store.submissions().items() if item.get("status") == "accepted"]
    return sorted(members, key=lambda member: member[1].get("submitted_at", 0))


def earlier_tasks(store: Store, seed: str | None = None) -> list[tuple[str, Path]]:
    """Tasks earlier runs of the project accepted, as the library keeps them (retired ones left
    out), each named with its run: a new task must not repeat them either. A seed handed in again
    is not compared with its own earlier copy."""
    library = Library(project_of(store))
    return [(f"{item['task']} (accepted in run {item.get('run')})", library.path(item["id"]) / "task")
            for item in library.items("task")
            if item.get("run") != store.root.name and item["id"] != seed and (library.path(item["id"]) / "task").is_dir()]


def run_bases(store: Store, task: Path) -> list[dict]:
    """The run's base image records a Harbor task's Dockerfiles start from."""
    from trajevo.production.assignments import bases
    known = {item["tag"]: item for item in bases(store)}
    used = []
    for file in task.rglob("*Dockerfile*"):
        if file.is_file():
            for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].upper() == "FROM" and parts[1] in known and known[parts[1]] not in used:
                    used.append(known[parts[1]])
    return used
