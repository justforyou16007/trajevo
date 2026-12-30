"""A run on disk: its manifest, content-addressed snapshots, submissions, the evaluation ledger and
the load the desk sets. `Layout` says where each of them is kept."""
from __future__ import annotations

from dataclasses import dataclass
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

# The layout of a run directory and what its files mean. Raise it when a run made before could no
# longer be continued as it is; additions that can be missing (with a default) do not raise it.
RUN_FORMAT = 1
DEBRIS = ("__pycache__", ".pytest_cache")  # left by running code, never part of a frozen snapshot

# Canonical lifecycle status vocabularies shared across supervisor, archive, notify, submit and reuse.
RUN_ENDED = ("completed", "incomplete", "budget_exhausted", "stopped", "interrupted")
ASSIGNMENT_LIVE = ("new", "running", "blocked", "evaluating")
ASSIGNMENT_ENDED = ("accepted", "unfinished", "cancelled")
SUBMISSION_FINAL = ("accepted", "rejected")


@dataclass(frozen=True)
class Layout:
    """Where a run keeps what, grouped by who may read it:

        run.json     the run's state: format, request, configuration, assignments, sessions
        plan/        what the desk decides: directions.json, target.json, load.json
        references/  the original tasks (texts/), their scope.json and the desk's analysis.md
        shared/      for every assignment to read and add to: collected materials/, reusable components/
        work/        each direction's world and notes, and each assignment's workspace
        evidence/    what counting and export rest on, never changed once written: frozen tasks,
                     environments and base image contexts, submissions, evaluations, the model calls
                     of trials and reviews, and the ledger over every verdict
        export/      the training data
        logs/        what running it left: the supervisor's log, events for the desk, message
                     threads, session event streams and model calls, job logs, failed trials,
                     image builds, check output and model usage
        private/     credentials and process control, never shared: gateway tokens and
                     configuration, session homes and environments, launch and stop markers,
                     evaluation slots, undelivered messages, locks
    """
    root: Path

    @property
    def run_json(self) -> Path:
        return self.root / "run.json"

    # The desk's plan
    @property
    def plan(self) -> Path:
        return self.root / "plan"

    @property
    def directions(self) -> Path:
        return self.plan / "directions.json"

    @property
    def target(self) -> Path:
        return self.plan / "target.json"

    @property
    def load(self) -> Path:
        return self.plan / "load.json"

    # What assignments read
    @property
    def references(self) -> Path:
        return self.root / "references"

    @property
    def reference_texts(self) -> Path:
        return self.references / "texts"

    @property
    def shared(self) -> Path:
        return self.root / "shared"

    @property
    def materials(self) -> Path:
        return self.shared / "materials"

    @property
    def components(self) -> Path:
        return self.shared / "components"

    @property
    def work(self) -> Path:
        return self.root / "work"

    # Evidence
    @property
    def evidence(self) -> Path:
        return self.root / "evidence"

    @property
    def tasks(self) -> Path:
        return self.evidence / "tasks"

    @property
    def environments(self) -> Path:
        return self.evidence / "environments"

    @property
    def bases(self) -> Path:
        return self.evidence / "bases"

    @property
    def submissions(self) -> Path:
        return self.evidence / "submissions"

    @property
    def evaluations(self) -> Path:
        return self.evidence / "evaluations"

    @property
    def trial_calls(self) -> Path:
        """Model calls of solver, simulated user and judge: what trajectories are made of."""
        return self.evidence / "model-calls"

    @property
    def ledger(self) -> Path:
        return self.evidence / "ledger.jsonl"

    @property
    def export(self) -> Path:
        return self.root / "export"

    # Logs
    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def supervisor_log(self) -> Path:
        return self.logs / "supervisor.log"

    @property
    def events(self) -> Path:
        return self.logs / "events.jsonl"

    @property
    def threads(self) -> Path:
        return self.logs / "threads"

    @property
    def sessions(self) -> Path:
        return self.logs / "sessions"

    @property
    def session_calls(self) -> Path:
        """Model calls of producer sessions (and the desk's): how the tasks were made."""
        return self.logs / "model-calls"

    @property
    def job_logs(self) -> Path:
        return self.logs / "jobs"

    @property
    def failed_trials(self) -> Path:
        return self.logs / "failed-trials"

    @property
    def builds(self) -> Path:
        return self.logs / "builds"

    @property
    def checks(self) -> Path:
        return self.logs / "checks"

    @property
    def usage(self) -> Path:
        return self.logs / "usage.json"

    # Private
    @property
    def private(self) -> Path:
        return self.root / "private"

    @property
    def access(self) -> Path:
        return self.private / "access.json"

    @property
    def gateway_config(self) -> Path:
        return self.private / "gateway"

    @property
    def homes(self) -> Path:
        return self.private / "homes"

    @property
    def env(self) -> Path:
        return self.private / "env"

    @property
    def launch(self) -> Path:
        return self.private / "launch.json"

    @property
    def stop(self) -> Path:
        return self.private / "stop"

    @property
    def slots(self) -> Path:
        return self.private / "slots"

    @property
    def jobs(self) -> Path:
        """Running evaluations and Harbor jobs: their process records and controls."""
        return self.private / "jobs"

    @property
    def decisions(self) -> Path:
        return self.private / "decisions"

    @property
    def outbox(self) -> Path:
        return self.private / "outbox"

    @property
    def desk_state(self) -> Path:
        return self.private / "desk"

    @property
    def empty_task(self) -> Path:
        return self.private / "empty-task"

    def lock(self, name: str) -> Path:
        return self.private / "locks" / f"{name}.lock"


def run_dirs(project: Path) -> list[Path]:
    """Every run directory of the project."""
    return sorted(path.parent for path in project.glob("runs/*/run.json"))


# Limits that may change when a run continues; nothing they produce depends on them.
ADJUSTABLE = {"paseo": ("max_runs",), "sessions": ("max_running", "poll_s", "autocompact_tokens"),
              "harbor": ("timeout_s", "concurrency"),
              "harness": ("timeout_s", "concurrency"),
              "kernel": ("min_speedup", "bench_warmup", "bench_iters", "max_cases",
                         "private_case_ratio", "screen_enabled", "dag_dedup_enabled",
                         "dag_similarity_threshold"),
              "budget": ("seconds", "evaluations", "author_nudges", "infrastructure_retries", "unfinished_assignments"),
              "assignments": ("max_revisions", "extra_revisions", "decide_minutes", "remind_minutes", "backstop_minutes",
                              "grace_minutes", "max_depth", "max_family_descendants", "saturation", "over_share",
                              "salvage_enabled", "salvage_max_revisions", "salvage_backstop_minutes",
                              "tasks_per_session", "session_reuse_max_tokens"),
              "export": ("max_reasoning_chars",)}  # what the export holds of the tries; production is the same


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
            # Windows can briefly deny the directory rename while an indexer scans the fresh copy.
            for attempt in range(10):
                try:
                    os.replace(temporary, destination)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.3 * (attempt + 1))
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
    def __init__(self, root: Path, texts_cache: dict[str, tuple[tuple[int, int], str]] | None = None):
        self.root = root.resolve()
        self.layout = Layout(self.root)
        self.path = self.layout.run_json
        self.data = read_json(self.path)
        # Each submission file's text by name, with the size and modification time it was read at:
        # a long-lived process (the supervisor, the progress page) reads only what changed.
        self._texts: dict[str, tuple[tuple[int, int], str]] = {} if texts_cache is None else texts_cache
        if self.data.get("format") != RUN_FORMAT:
            raise ConfigError(f"{self.root.name} is not a run of this TrajEvo (run format {RUN_FORMAT}); create a new run")

    @classmethod
    def create(cls, root: Path, config: Config, prompt: str, inputs: list[str] | None = None) -> Store:
        root = root.resolve()
        if root.exists() and any(root.iterdir()):
            raise ConfigError(f"{root} is not empty; a new run needs a new name")
        root.mkdir(parents=True, exist_ok=True)
        write_json(Layout(root).run_json, {
            "format": RUN_FORMAT, "id": secrets.token_hex(6), "created_at": time.time(),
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
        return FileLock(str(self.layout.lock("run")), timeout=0)

    def manifest_lock(self) -> FileLock:
        """Serializes writes of run.json, which the supervisor and short commands both make."""
        return FileLock(str(self.layout.lock("manifest")), timeout=30, is_singleton=True)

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
        path = self.layout.load
        current = read_json(path) if path.exists() else {}
        return {"producers": current.get("producers", config.sessions.max_running),
                "trials": current.get("trials", config.harness.concurrency),
                "harbor": current.get("harbor", config.harbor.concurrency)}

    def set_load(self, config: Config, **values: int | None) -> dict:
        with FileLock(str(self.layout.lock("load")), timeout=10):
            current = self.load(config)
            for name, value in values.items():
                if value is not None:
                    if isinstance(value, bool) or not isinstance(value, int) or value < (0 if name == "producers" else 1):
                        raise ConfigError(f"{name} must be a whole number of at least {0 if name == 'producers' else 1}")
                    current[name] = value
            write_json(self.layout.load, current)
            return current

    # Directions and references: their own files, written by the desk's commands while the
    # supervisor, which owns run.json, may be running.

    def directions(self) -> list[dict]:
        path = self.layout.directions
        return read_json(path) if path.is_file() else []

    def direction(self, name: str) -> dict:
        for item in self.directions():
            if item["id"] == name:
                return item
        raise ConfigError(f"no direction {name} in {self.root.name}")

    def target(self) -> int:
        """How many accepted tasks the run wants in all (0 before the desk has planned)."""
        path = self.layout.target
        return int(read_json(path)["target"]) if path.is_file() else 0

    def references(self) -> dict | None:
        path = self.layout.references / "scope.json"
        return read_json(path) if path.is_file() else None

    def workspace(self, direction: str) -> Path:
        """What a direction's assignments share: notes, claims and the desk's guidance."""
        return self.layout.work / direction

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
        _, frozen = freeze(source, self.layout.tasks, key)
        return frozen.name, frozen

    def environment(self, source: Path) -> tuple[str, Path]:
        return freeze(source, self.layout.environments, lambda content: content[:16])

    def submission_lock(self, key: str) -> FileLock:
        return FileLock(str(self.layout.lock(f"submission-{key}")), timeout=-1)

    def _text(self, name: str, path: str, stamp: tuple[int, int]) -> str:
        known = self._texts.get(name)
        if known and known[0] == stamp:
            return known[1]
        with open(path, encoding="utf-8") as stream:
            text = stream.read()
        self._texts[name] = (stamp, text)
        return text

    def submission(self, key: str) -> dict | None:
        path = self.layout.submissions / f"{key}.json"
        for attempt in range(20):
            try:
                stat = path.stat()
                return json.loads(self._text(path.name, str(path), (stat.st_size, stat.st_mtime_ns)))
            except FileNotFoundError:
                return None
            except PermissionError:  # Windows: another process is replacing it this instant
                if os.name != "nt" or attempt == 19:
                    raise
                time.sleep(0.05)
        return None

    def save_submission(self, key: str, data: dict) -> None:
        write_json(self.layout.submissions / f"{key}.json", data)
        self._texts.pop(f"{key}.json", None)

    def submissions(self) -> dict[str, dict]:
        """Every submission, oldest first. Each call returns new objects: callers may change them."""
        found, seen = [], set()
        try:
            entries = list(os.scandir(self.layout.submissions))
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
