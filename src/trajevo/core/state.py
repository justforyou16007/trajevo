"""Run identity, content-addressed submissions and atomic state."""
from __future__ import annotations

import hashlib
from pathlib import Path
import secrets
import time
import tempfile
import os

from filelock import FileLock

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import DIRECTORY, FILE, copy_tree, read_json, remove_tree, walk_tree, write_json

SCHEMA = 3


def tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for rel, path, kind in walk_tree(root, include_dirs=True):
        if kind == DIRECTORY:
            digest.update(b"directory\0" + rel.encode() + b"\0")
            continue
        if kind != FILE:
            raise ConfigError(f"links and special files are not allowed in submitted tasks: {rel}")
        digest.update(rel.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


class Store:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.path = self.root / "run.json"
        self.data = read_json(self.path)
        if self.data.get("schema_version") != SCHEMA:
            raise ConfigError("unsupported run format; create a new --out directory")

    @classmethod
    def create(cls, root: Path, config: Config, prompt: str, target: int | None) -> Store:
        root = root.resolve()
        if root.exists() and any(root.iterdir()):
            raise ConfigError("--out must be empty for new work; use resume for an existing run")
        root.mkdir(parents=True, exist_ok=True)
        write_json(root / "run.json", {
            "schema_version": SCHEMA, "id": secrets.token_hex(6), "created_at": time.time(),
            "prompt": prompt, "cwd": str(Path.cwd().resolve()), "target": target,
            "config": config.public(), "config_sha256": config.fingerprint(), "status": "new",
            "elapsed_s": 0, "actors": {}, "services": {}, "scenes": [], "submissions": {},
        })
        return cls(root)

    @property
    def analysis_workspace(self) -> Path:
        """Where host analysis works. Named after the run, because Paseo lists a session under the
        last part of its directory and every run's analysis would otherwise read "analysis"."""
        recorded = self.data["actors"].get("analysis", {}).get("workspace")
        return Path(recorded) if recorded else self.root / "work" / f"{self.root.name}-analysis"

    def save(self) -> None:
        write_json(self.path, self.data)

    def checked_revisions(self, scene: str, task: str) -> int:
        """How many revisions of one task were checked; unscored infrastructure errors do not count."""
        return sum(item.get("scene") == scene and item.get("task") == task and item.get("status") in ("evaluating", "accepted", "rejected")
                   for item in self.data["submissions"].values())

    def used_submissions(self) -> int:
        return sum(item.get("status") in ("evaluating", "accepted", "rejected")
                   for item in self.data["submissions"].values())

    def lock(self) -> FileLock:
        return FileLock(str(self.root / ".run.lock"), timeout=0)

    def check_config(self, config: Config) -> None:
        if self.data["config_sha256"] == config.fingerprint():
            return
        def without_adjustable(data):
            result = {key: value for key, value in data.items() if key != "desk"}  # the desk is not part of a run
            result["roles"] = {name: role for name, role in data["roles"].items() if name != "desk"}
            # Limits on time, on spending and on how much runs at once may change when continuing;
            # nothing they produce depends on them.
            for section, fields in (("paseo", ("timeout_s", "max_authors", "max_runs")), ("harbor", ("timeout_s", "concurrency")),
                                    ("budget", ("seconds", "submissions", "revisions_per_task"))):
                result[section] = {key: value for key, value in data[section].items() if key not in fields}
            return result
        if without_adjustable(self.data["config"]) != without_adjustable(config.public()):
            raise ConfigError("execution configuration changed; use a new --out directory")

    def snapshot(self, source: Path, scene: str, name: str, mode: dict | None = None) -> tuple[str, Path]:
        import json
        content = tree_digest(source)
        digest = hashlib.sha256((content + json.dumps(mode or {}, sort_keys=True)).encode()).hexdigest()
        key = f"{scene}-{name}-{digest[:16]}"
        destination = self.root / "tasks" / key
        if not destination.exists():
            destination.parent.mkdir(exist_ok=True)
            temporary = Path(tempfile.mkdtemp(dir=destination.parent, prefix=".submit-"))
            try:
                copy_tree(source, temporary)
                if tree_digest(temporary) != content:
                    raise ConfigError("task changed during submission; submit it again after writing finishes")
                os.replace(temporary, destination)
            finally:
                if temporary.exists():
                    remove_tree(temporary)
        elif tree_digest(destination) != content:
            raise ConfigError("stored task snapshot changed; do not reuse corrupted evidence")
        return key, destination

    def task(self, scene: str, relative: str) -> Path:
        base = (self.root / "work" / scene).resolve()
        path = (base / relative).resolve()
        if not path.is_relative_to(base) or path == base or not path.is_dir():
            raise ConfigError("task must be an existing directory inside this author's workspace")
        return path
