"""What a derive assignment's page shows of its parent, so the session starts from it instead of
opening the parent's files and the environment's sources one by one (an earlier derive session
made about 150 calls, half of them reads of these files): the parent's own files, in full where
they are small, and the tools of the environment it ran on, as the host listed them."""
from __future__ import annotations

import json
from pathlib import Path

from trajevo.core.fsutil import FILE, read_json, walk_tree
from trajevo.core.state import Store

PAGE_BUDGET = 60_000  # characters of the parent's files on the page; larger files are described
WHOLE_FILE = 12_000  # a file at most this long is shown whole while the budget lasts (a verifier fits)
FIRST = ("task.json", "task.toml", "instruction.md", "persona.md", "system.md", "solution.json")


def compact_json(text: str) -> str:
    """JSON with one line per top-level field and per item of a top-level list: the same data in a
    third of the lines an indented file takes."""
    try:
        data = json.loads(text)
    except ValueError:
        return text

    def one(value) -> str:
        if isinstance(value, list) and value:
            return "[\n  " + ",\n  ".join(json.dumps(item, ensure_ascii=False) for item in value) + "\n ]"
        return json.dumps(value, ensure_ascii=False)
    if isinstance(data, dict):
        return "{\n" + ",\n".join(f" {json.dumps(key, ensure_ascii=False)}: {one(value)}" for key, value in data.items()) + "\n}"
    return one(data)


def describe_json(text: str) -> str:
    """The shape of a JSON file too large to show: its keys and the size of each part."""
    try:
        data = json.loads(text)
    except ValueError:
        return "(not JSON)"
    if isinstance(data, dict):
        return "object: " + ", ".join(f"{key} ({len(value)} items)" if isinstance(value, (list, dict)) else key
                                      for key, value in list(data.items())[:30])
    if isinstance(data, list):
        return f"list of {len(data)} items" + (f"; each with {', '.join(list(data[0])[:20])}" if data and isinstance(data[0], dict) else "")
    return type(data).__name__


def parent_files(task: Path) -> str:
    """The parent's copy in the workspace, file by file: the request, settings, reference solution
    and checks first, then its data."""
    if not task.is_dir():
        return "(not copied yet)"
    files = [(relative, path) for relative, path, kind in walk_tree(task) if kind == FILE]
    files.sort(key=lambda item: (FIRST.index(item[0]) if item[0] in FIRST else len(FIRST) + (not item[0].startswith("tests/")), item[0]))
    budget, parts, described = PAGE_BUDGET, [], []
    for relative, path in files:
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            described.append(f"- `{relative}`: binary, {path.stat().st_size} bytes")
            continue
        if relative.endswith(".json"):
            text = compact_json(text)
        if len(text) <= WHOLE_FILE and len(text) <= budget:
            budget -= len(text)
            fence = "json" if relative.endswith(".json") else "python" if relative.endswith(".py") else ""
            parts.append(f"### `{relative}`\n\n```{fence}\n{text.rstrip()}\n```")
        else:
            shape = describe_json(text) if relative.endswith(".json") else f"{len(text.splitlines())} lines"
            described.append(f"- `{relative}`: {len(text)} characters, {shape}")
    if described:
        parts.append("### Larger files (read them when your change needs them)\n\n" + "\n".join(described))
    return "\n\n".join(parts)


def tool_list(store: Store, digest: str | None) -> str | None:
    """The tools of a frozen environment as its servers announced them to the host: what the
    agent (and the simulated user) can call, with their arguments. None when not listed yet."""
    path = store.root / "evaluations" / f"environment-{(digest or '')[:16]}" / "tools.json"
    if not digest or not path.is_file():
        return None
    try:
        tools = read_json(path)
    except (OSError, ValueError):
        return None
    lines = []
    for side in ("agent", "user"):
        if tools.get(side):
            lines.append(f"**{side} tools**" + (" (the simulated user's, never the agent's)" if side == "user" else ""))
        for tool in tools.get(side, []):
            schema = tool.get("inputSchema") or {}
            required = set(schema.get("required") or [])
            arguments = ", ".join(f"{name}{'' if name in required else '?'}: {(spec or {}).get('type', '')}"
                                  + (f" [{'|'.join(map(str, spec['enum']))}]" if isinstance(spec, dict) and spec.get("enum") else "")
                                  for name, spec in (schema.get("properties") or {}).items())
            description = " ".join(str(tool.get("description", "")).split())[:240]
            lines.append(f"- `{tool['name']}({arguments})`: {description}")
    return "\n".join(lines)
