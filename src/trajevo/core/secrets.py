"""Credentials a run holds or issued, and removing them from text shown outside the run."""
from __future__ import annotations

from pathlib import Path

from trajevo.core.config import Config
from trajevo.core.fsutil import read_json


def run_secrets(root: Path, config: Config | None = None) -> set[str]:
    """Upstream keys of `config`, plus every gateway token, issued key and session password the run
    at `root` (a run or the desk) keeps under private/."""
    values = [e.api_key.get_secret_value() for e in config.endpoints.values() if e.api_key] if config else []
    for name in ("access.json", "issued.json"):
        path = root / "private" / name
        if path.is_file():
            values.extend(read_json(path).values())
    values.extend(read_json(path).get("password") for path in (root / "private").glob("*-connection.json"))
    gateway = root / "private/gateway-config/gateway.json"
    if gateway.is_file():
        values.extend(e.get("api_key") for e in read_json(gateway).get("endpoints", {}).values())
    return {value for value in values if isinstance(value, str) and value}


def scrub(text: str, values: set[str]) -> str:
    for value in sorted(values, key=len, reverse=True):  # a longer secret may contain a shorter one
        text = text.replace(value, "[redacted]")
    return text


def redact(root: Path, text: str, config: Config | None = None) -> str:
    return scrub(text, run_secrets(root, config))
