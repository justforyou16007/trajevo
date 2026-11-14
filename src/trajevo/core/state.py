"""A run on disk: its manifest, content-addressed snapshots, submissions, the evaluation ledger and
the load the desk sets.

    run.json              request, inputs, sessions, assignments, status
    directions.json       the desk's directions, replaced whenever it plans again; target.json the run's target
    load.json             producer sessions and evaluation slots at once, changed by `trajevo load`
    tasks/<key>/          a submitted task, frozen;   environments/<digest>/   a frozen environment
    submissions/<key>.json  one submission's verdicts;   evaluations/<key>/   its evidence
    ledger.jsonl          a hash chain over every verdict, so an edited result is noticed
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import secrets
from typing import Callable
import time
import tempfile
import json
import os

from filelock import FileLock

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import DIRECTORY, FILE, copy_tree, read_json, remove_tree, walk_tree, write_json

SCHEMA = 7
ARCHIVE = "runs/_archive"  # runs of older formats, kept for what they made and learned
DEBRIS = ("__pycache__", ".pytest_cache")  # left by running code, never part of a frozen snapshot


def run_dirs(project: Path) -> list[Path]:
    """Every run directory of a project, archived ones too: what reads what runs made (the wiki,
    its source checks) must see them all."""
    return sorted(path.parent for pattern in ("runs/*/run.json", f"{ARCHIVE}/*/run.json")
                  for path in project.glob(pattern))


# Limits that may change when a run continues; nothing they produce depends on them.
ADJUSTABLE = {"paseo": ("max_runs",), "sessions": ("max_running", "poll_s"), "harbor": ("timeout_s", "concurrency"),
              "harness": ("timeout_s", "concurrency"),
              "budget": ("seconds", "evaluations", "author_nudges", "infrastructure_retries", "unfinished_assignments"),
              "assignments": ("max_revisions", "extra_revisions", "decide_minutes", "remind_minutes", "backstop_minutes",
                              "grace_minutes", "max_depth", "saturation", "over_share"),
              "export": ("pairs",)}  # retired: runs recorded with it continue without it


def tree_digest(root: Path, skip: tuple[str, ...] = ()) -> str:
    """The content of a tree; directories named in `skip` (anywhere in it) are left out."""
    digest = hashlib.sha256()
    for rel, path, kind in walk_tree(root, include_dirs=True):
        if skip and set(rel.split("/")) & set(skip):
            continue
        if kind == DIRECTORY:
            digest.update(b"directory\0" + rel.encode() + b"\0")
            continue
        if kind != FILE:
            raise ConfigError(f"links and special files are not allowed in submitted work: {rel}")
        digest.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def freeze(source: Path, parent: Path, name: Callable[[str], str]) -> tuple[str, Path]:
    """Copy `source` once under `parent`, named by `name(digest)`, and return the digest and the
    copy. The digest is taken of the copy, so a source changing meanwhile cannot be stored under a
    name that is not its content. An existing copy must still match."""
    parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(dir=parent, prefix=".freeze-"))
    try:
        copy_tree(source, temporary, exclude=DEBRIS)
        content = tree_digest(temporary)
        destination = parent / name(content)
        if destination.exists():
            if tree_digest(destination, DEBRIS) != content:  # bytecode written into it since does not count
                raise ConfigError(f"stored snapshot {destination.name} changed; do not reuse corrupted evidence")
            return content, destination
        try:
            os.replace(temporary, destination)
        except OSError:
            if not destination.exists():  # another submission froze the same content first
                raise
        return content, destination
    finally:
        if temporary.exists():
            remove_tree(temporary)


def recorded_with_defaults(recorded: dict) -> dict:
    """A run's recorded configuration with the settings added to TrajEvo since filled with their
    defaults: a run continues under a newer version unless a setting it would produce with differs."""
    defaults = Config.model_validate({"endpoints": {"main": {"upstream": "https://example.invalid"}}}).public()
    filled = dict(recorded)
    for section, values in defaults.items():
        if section in ("endpoints", "roles"):
            continue
        if section not in filled:
            filled[section] = values
        elif isinstance(values, dict) and isinstance(filled[section], dict):
            filled[section] = {**{key: value for key, value in values.items() if key not in filled[section]}, **filled[section]}
    return filled


class Store:
    def __init__(self, root: Path, *, any_schema: bool = False):
        """A run of this format; with `any_schema`, a run of any format, only to read what it made
        (the wiki and the library), never to continue it."""
        self.root = root.resolve()
        self.path = self.root / "run.json"
        self.data = read_json(self.path)
        # Each submission file's text by name, with the size and modification time it was read at:
        # a long-lived process (the supervisor, the progress page) reads only what changed.
        self._texts: dict[str, tuple[tuple[int, int], str]] = {}
        if self.data.get("schema_version") != SCHEMA and not any_schema:
            raise ConfigError("unsupported run format; create a new run")

    @classmethod
    def create(cls, root: Path, config: Config, prompt: str, inputs: list[str] | None = None) -> Store:
        root = root.resolve()
        if root.exists() and any(root.iterdir()):
            raise ConfigError(f"{root} is not empty; a new run needs a new name")
        root.mkdir(parents=True, exist_ok=True)
        write_json(root / "run.json", {
            "schema_version": SCHEMA, "id": secrets.token_hex(6), "created_at": time.time(),
            "prompt": prompt, "inputs": list(inputs or []), "cwd": str(Path.cwd().resolve()),
            "config": config.public(), "config_sha256": config.fingerprint(), "status": "new",
            "elapsed_s": 0, "actors": {}, "assignments": {}, "paused": {}, "services": {},
        })
        return cls(root)

    def save(self) -> None:
        with self.manifest_lock():
            write_json(self.path, self.data)

    def reload(self) -> None:
        self.data = read_json(self.path)

    def lock(self) -> FileLock:
        """Held by the run's supervisor while it works on the run."""
        return FileLock(str(self.root / ".run.lock"), timeout=0)

    def manifest_lock(self) -> FileLock:
        """Serializes writes of run.json, which the supervisor and short commands both make."""
        return FileLock(str(self.root / ".manifest.lock"), timeout=30, is_singleton=True)

    def update(self, **changes) -> None:
        """Change run.json fields from a process that is not the run's supervisor."""
        with self.manifest_lock():
            self.reload()
            self.data.update(changes)
            write_json(self.path, self.data)

    def check_config(self, config: Config) -> None:
        if self.data["config_sha256"] == config.fingerprint():
            return
        def without_adjustable(data):
            result = {key: value for key, value in data.items() if key != "desk"}
            result["roles"] = {name: role for name, role in data["roles"].items() if name != "desk"}
            for section, fields in ADJUSTABLE.items():
                result[section] = {key: value for key, value in data.get(section, {}).items() if key not in fields}
            return result
        if without_adjustable(recorded_with_defaults(self.data["config"])) != without_adjustable(config.public()):
            raise ConfigError("the configuration changed in what this run produces with (models, endpoints, export); "
                              "fork the run to produce with the new configuration")

    # Load: what runs at once, set by the desk

    def load(self, config: Config) -> dict:
        path = self.root / "load.json"
        current = read_json(path) if path.exists() else {}
        return {"producers": current.get("producers", config.sessions.max_running),
                "trials": current.get("trials", config.harness.concurrency),
                "harbor": current.get("harbor", config.harbor.concurrency)}

    def set_load(self, config: Config, **values: int | None) -> dict:
        with FileLock(str(self.root / "load.json.lock"), timeout=10):
            current = self.load(config)
            for name, value in values.items():
                if value is not None:
                    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if name == "producers" else 1):
                        raise ConfigError(f"{name} must be a whole number of at least {0 if name == 'producers' else 1}")
                    current[name] = value
            write_json(self.root / "load.json", current)
            return current

    # Directions and references: their own files, written by the desk's commands while the
    # supervisor, which owns run.json, may be running.

    def directions(self) -> list[dict]:
        path = self.root / "directions.json"
        return read_json(path) if path.is_file() else []

    def direction(self, name: str) -> dict:
        for item in self.directions():
            if item["id"] == name:
                return item
        raise ConfigError(f"no direction {name} in {self.root.name}")

    def target(self) -> int:
        """How many accepted tasks the run wants in all: the desk's target, or the directions' shares
        added up."""
        path = self.root / "target.json"
        if path.is_file():
            return int(read_json(path)["target"])
        return sum(item.get("count") or 0 for item in self.directions())

    def references(self) -> dict | None:
        path = self.root / "references/scope.json"
        return read_json(path) if path.is_file() else None

    def workspace(self, direction: str) -> Path:
        """What a direction's assignments share: notes, claims and the desk's guidance."""
        return self.root / "work" / direction

    def assignments(self) -> dict[str, dict]:
        return self.data.get("assignments", {})

    def assignment_dir(self, assignment: str) -> Path:
        """The workspace of one assignment: its own tasks and, on the harness track, its environment."""
        item = self.assignments().get(assignment)
        if item is None:
            raise ConfigError(f"no assignment {assignment} in {self.root.name}")
        return self.workspace(item["direction"]) / assignment

    # Submissions

    def snapshot(self, source: Path, direction: str, name: str, extra: str = "") -> tuple[str, Path]:
        """Freeze a task; its revision names the direction, the task and its content (with `extra`,
        the environment it runs on)."""
        def key(content: str) -> str:
            return f"{direction}-{name}-{hashlib.sha256((content + extra).encode()).hexdigest()[:16]}"
        content, frozen = freeze(source, self.root / "tasks", key)
        return frozen.name, frozen

    def environment(self, source: Path) -> tuple[str, Path]:
        return freeze(source, self.root / "environments", lambda content: content[:16])

    def submission_lock(self, key: str) -> FileLock:
        (self.root / "submissions").mkdir(exist_ok=True)
        return FileLock(str(self.root / "submissions" / f".{key}.lock"), timeout=-1)

    def _text(self, name: str, path: str, stamp: tuple[int, int]) -> str:
        known = self._texts.get(name)
        if known and known[0] == stamp:
            return known[1]
        with open(path, encoding="utf-8") as stream:
            text = stream.read()
        self._texts[name] = (stamp, text)
        return text

    def submission(self, key: str) -> dict | None:
        path = self.root / "submissions" / f"{key}.json"
        try:
            stat = path.stat()
            return json.loads(self._text(path.name, str(path), (stat.st_size, stat.st_mtime_ns)))
        except FileNotFoundError:
            return None

    def save_submission(self, key: str, data: dict) -> None:
        write_json(self.root / "submissions" / f"{key}.json", data)
        self._texts.pop(f"{key}.json", None)

    def submissions(self) -> dict[str, dict]:
        """Every submission, oldest first. Each call returns new objects: callers may change them."""
        found, seen = [], set()
        try:
            entries = list(os.scandir(self.root / "submissions"))
        except FileNotFoundError:
            entries = []
        for entry in entries:
            if not entry.name.endswith(".json") or not entry.is_file():
                continue
            seen.add(entry.name)
            try:
                stat = entry.stat()
                found.append((entry.name[:-5], json.loads(self._text(entry.name, entry.path, (stat.st_size, stat.st_mtime_ns)))))
            except (OSError, ValueError):
                self._texts.pop(entry.name, None)
                continue  # being written; the next read sees it
        for name in [name for name in self._texts if name not in seen]:
            del self._texts[name]
        return dict(sorted(found, key=lambda item: (item[1].get("submitted_at", 0), item[0])))

    def evaluated(self) -> int:
        return sum(item.get("status") in ("accepted", "rejected") for item in self.submissions().values())
