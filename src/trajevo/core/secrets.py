"""Credentials a run holds or issued, and removing them from text shown outside the run."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re

from trajevo.core.config import Config
from trajevo.core.fsutil import read_json
from trajevo.core.state import Layout

# The gateway issues every session and trial a key of 64 hex digits, and a run issues thousands. Any
# such key in a text lies inside a run of hex digits, so a text is searched once, run by run, instead
# of once per key; the few other credentials (upstream keys, role secrets) are looked for as they are.
HEX_KEY = re.compile(r"[0-9a-f]{64}")
HEX_RUN = re.compile(r"[0-9a-f]{64,}")
HEX_RUN_BYTES = re.compile(rb"[0-9a-f]{64,}")


def run_secrets(root: Path, config: Config | None = None) -> set[str]:
    """Upstream keys of `config`, plus every gateway token and issued key the run at `root` (a run
    or the desk) keeps under private/."""
    layout = Layout(root)
    values = [e.api_key.get_secret_value() for e in config.endpoints.values() if e.api_key] if config else []
    for path in (layout.access, layout.private / "issued.json"):
        if path.is_file():
            values.extend(read_json(path).values())
    gateway = layout.gateway_config / "gateway.json"
    if gateway.is_file():
        values.extend(e.get("api_key") for e in read_json(gateway).get("endpoints", {}).values())
    return {value for value in values if isinstance(value, str) and value}


class Credentials:
    """A set of credentials, found in or removed from a text in one pass over it."""

    def __init__(self, values: set[str] | frozenset[str]):
        self.hex = {value for value in values if HEX_KEY.fullmatch(value)}
        self.other = sorted((value for value in values if value not in self.hex), key=len, reverse=True)
        self.other_bytes = [value.encode() for value in self.other]

    def _keys_in(self, run: str) -> list[tuple[int, int]]:
        """Where keys stand in a run of hex digits: (start, end) within it, left to right, keys
        that overlap merged into one span."""
        if len(run) == 64:
            return [(0, 64)] if run in self.hex else []
        found: list[tuple[int, int]] = []
        for at in range(len(run) - 63):
            if run[at:at + 64] in self.hex:
                if found and at <= found[-1][1]:
                    found[-1] = (found[-1][0], at + 64)
                else:
                    found.append((at, at + 64))
        return found

    def found(self, text: str) -> bool:
        if any(value in text for value in self.other):
            return True
        return bool(self.hex) and any(self._keys_in(match.group()) for match in HEX_RUN.finditer(text))

    def found_bytes(self, data: bytes) -> bool:
        if any(value in data for value in self.other_bytes):
            return True
        return bool(self.hex) and any(self._keys_in(match.group().decode()) for match in HEX_RUN_BYTES.finditer(data))

    def scrub(self, text: str) -> str:
        for value in self.other:  # a longer secret may contain a shorter one
            text = text.replace(value, "[redacted]")
        if not self.hex:
            return text

        def hidden(match: re.Match) -> str:
            run, out, last = match.group(), [], 0
            for start, end in self._keys_in(run):
                out += [run[last:start], "[redacted]"]
                last = end
            return "".join(out) + run[last:]
        return HEX_RUN.sub(hidden, text)


@lru_cache(maxsize=8)
def _credentials(values: frozenset[str]) -> Credentials:
    return Credentials(values)


def credentials(values: set[str]) -> Credentials:
    return _credentials(frozenset(values))


def scrub(text: str, values: set[str]) -> str:
    return credentials(values).scrub(text)


def redact(root: Path, text: str, config: Config | None = None) -> str:
    return scrub(text, run_secrets(root, config))
