"""What a derive assignment's page shows of its parent, so the session starts from it instead of
opening the parent's files and the environment's sources one by one (an earlier derive session
made about 150 calls, half of them reads of these files): the files that make the task (request,
settings, reference solution, checks) in full where they are small, the shape of its data files,
and the names of the tools of the environment it ran on, their arguments in `parent/tools.md`.

The data files and the tools' arguments stay out of the page: sessions read the page again each
time their context is compacted (five or six times), and the parent's data made half of it while
being read from the workspace's files as well."""
from __future__ import annotations

import json
from pathlib import Path

from trajevo.core.fsutil import FILE, read_json, walk_tree
from trajevo.core.state import Store

PAGE_BUDGET = 30_000  # characters of the parent's files on the page; larger files are described
LISTED = 40  # data and larger files described on the page, each in at most 300 characters
WHOLE_FILE = 12_000  # a file at most this long is shown whole while the budget lasts (a verifier fits)
MAX_DESCRIBE_BYTES = 2 * 1024 * 1024  # larger seed/data files are summarized by size without full JSON parse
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
    and checks shown, then the shape of its data files (seed and the like), to be read there."""
    if not task.is_dir():
        return "(not copied yet)"
    files = [(relative, path) for relative, path, kind in walk_tree(task) if kind == FILE]
    files.sort(key=lambda item: (FIRST.index(item[0]) if item[0] in FIRST else len(FIRST) + (not item[0].startswith("tests/")), item[0]))
    budget, parts, described = PAGE_BUDGET, [], []
    for relative, path in files:
        try:
            size = path.stat().st_size
        except OSError:
            described.append(f"- `{relative}`: unreadable")
            continue
        if size > MAX_DESCRIBE_BYTES:
            described.append(f"- `{relative}`: {size / (1024 * 1024):.1f} MB (large file; inspect with targeted queries)")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            described.append(f"- `{relative}`: binary, {size} bytes")
            continue
        except OSError:
            described.append(f"- `{relative}`: unreadable ({size} bytes)")
            continue
        if relative.endswith(".json"):
            text = compact_json(text)
        makes_task = relative in FIRST or relative.startswith(("tests/", "solution/"))
        if makes_task and len(text) <= WHOLE_FILE and len(text) <= budget:
            budget -= len(text)
            fence = "json" if relative.endswith(".json") else "python" if relative.endswith(".py") else ""
            parts.append(f"### `{relative}`\n\n```{fence}\n{text.rstrip()}\n```")
        else:
            shape = describe_json(text) if relative.endswith(".json") else f"{len(text.splitlines())} lines"
            described.append(f"- `{relative}`: {len(text)} characters, {shape}")
    if described:
        more = f"\n- … and {len(described) - LISTED} more files" if len(described) > LISTED else ""
        parts.append("### Data and larger files (read them in your copy when your change needs them)\n\n"
                     + "\n".join(line[:300] for line in described[:LISTED]) + more)
    return "\n\n".join(parts)


def tool_names(store: Store, digest: str | None) -> str | None:
    """The names of a frozen environment's tools, agent's and simulated user's, on a line each."""
    path = store.layout.evaluations / f"environment-{(digest or '')[:16]}" / "tools.json"
    if not digest or not path.is_file():
        return None
    try:
        tools = read_json(path)
    except (OSError, ValueError):
        return None
    lines = [f"**{side} tools**: " + ", ".join(f"`{tool['name']}`" for tool in tools[side]) for side in ("agent", "user") if tools.get(side)]
    return "\n".join(lines) or None


def tool_list(store: Store, digest: str | None) -> str | None:
    """The tools of a frozen environment as its servers announced them to the host: what the
    agent (and the simulated user) can call, with their arguments. None when not listed yet."""
    path = store.layout.evaluations / f"environment-{(digest or '')[:16]}" / "tools.json"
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


def workspace_tree(work: Path, max_entries: int = 40) -> str:
    """Compact listing of a workspace's files so the producer skips opening `ls` / `Get-ChildItem`
    loops just to learn what is in its directory."""
    if not work.is_dir():
        return "(empty)"
    entries = []
    for relative, path, kind in walk_tree(work):
        if kind != FILE or relative.startswith((".claude/", ".agents/", ".trajevo/")):
            continue
        size = path.stat().st_size
        label = f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} B"
        entries.append(f"- `{relative}` ({label})")
    if not entries:
        return "(empty)"
    more = f"\n- … and {len(entries) - max_entries} more files" if len(entries) > max_entries else ""
    return "\n".join(entries[:max_entries]) + more


def solver_summary(evidence_dir: Path, parent: dict) -> str | None:
    """Compact summary (~2-4 KB) of the parent's solver attempts so a deriver does not have to ingest
    a 40-65 KB `parent/solver-001.md` transcript just to see what tools were called and where it
    hesitated or failed."""
    attempts = parent.get("attempts") or []
    lines = ["# Parent solver summary", ""]
    difficulty = parent.get("difficulty") or {}
    if difficulty.get("tries"):
        lines.append(f"Pass rate: {difficulty.get('passed')}/{difficulty.get('tries')} "
                     f"(reasoning_effort: `{parent.get('reasoning_effort') or 'default'}`).")
    for idx, att in enumerate(attempts, 1):
        status = "PASSED" if att.get("passed") else ("FAILED" if att.get("graded") else "UNSCORED")
        lines.append(
            f"\n## Try {idx}: {status} (stop={att.get('stop_reason')}, "
            f"tool_calls={att.get('agent_tool_calls')}, turns={att.get('assistant_turns')}, "
            f"reasoning_chars={att.get('reasoning_chars')})"
        )
        if att.get("reason"):
            lines.append(f"Verifier reason: {str(att['reason'])[:300]}")
        if att.get("problem"):
            lines.append(f"Problem: {str(att['problem'])[:300]}")
        res_path = evidence_dir / f"solver-{idx:03}" / "out" / "result.json"
        if res_path.is_file():
            try:
                res = read_json(res_path)
            except (OSError, ValueError):
                res = {}
            actions = [a for a in (res.get("actions") or []) if isinstance(a, dict)]
            if actions:
                lines.append("Actions:")
                for step, act in enumerate(actions[:60], 1):
                    args_s = json.dumps(act.get("arguments") or {}, ensure_ascii=False)
                    if len(args_s) > 120:
                        args_s = args_s[:117] + "…"
                    err = " [ERROR]" if act.get("error") else ""
                    side = f"[{act.get('side')}] " if act.get("side") not in (None, "agent") else ""
                    lines.append(f"{step}. {side}`{act.get('tool')}`({args_s}){err}")
                if len(actions) > 60:
                    lines.append(f"… ({len(actions) - 60} more actions)")
    if len(lines) <= 2:
        return None
    lines.append("\nFull transcript if you need a specific step's exact tool output: `parent/solver-001.md` (read with offset/limit).")
    return "\n".join(lines) + "\n"


def world_index(environment_dir: Path, max_chars: int = 8000) -> str | None:
    """Compact index of an environment's JSON data files (`base/`, `data/`) showing tables, record
    counts, sample IDs and titles, so producers do not spend dozens of PowerShell `Get-Content`
    calls just discovering what entities exist."""
    if not environment_dir.is_dir():
        return None
    json_files = []
    for sub in ("base", "data"):
        folder = environment_dir / sub
        if folder.is_dir():
            for rel, path, kind in walk_tree(folder):
                if kind == FILE and rel.endswith(".json"):
                    json_files.append((f"{sub}/{rel}", path))
    if not json_files:
        return None
    lines = ["# Environment data index", "", "Tables, counts, and sample IDs/titles in the environment's base data:", ""]
    budget = max_chars
    for rel, path in json_files[:40]:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_DESCRIBE_BYTES:
            block = f"## `{rel}` ({size / (1024 * 1024):.1f} MB)\n- large JSON file; query specific keys with Python"
            if len(block) <= budget:
                budget -= len(block)
                lines.append(block)
                lines.append("")
            continue
        try:
            data = read_json(path)
        except (OSError, ValueError):
            continue
        section_lines = [f"## `{rel}` ({size / 1024:.1f} KB)"]
        if isinstance(data, dict):
            for k, v in list(data.items())[:25]:
                if isinstance(v, dict):
                    keys = list(v.keys())
                    sample = ", ".join(f"`{x}`" for x in keys[:12])
                    more = f" … (+{len(keys) - 12})" if len(keys) > 12 else ""
                    # peek common title/name fields on first few items
                    titles = []
                    for kk in keys[:4]:
                        item = v[kk]
                        if isinstance(item, dict):
                            label = item.get("title") or item.get("name") or item.get("subject") or item.get("email")
                            if isinstance(label, str) and label.strip():
                                titles.append(f"{kk}={label.strip()[:40]}")
                    extra = f" — e.g. {'; '.join(titles)}" if titles else ""
                    section_lines.append(f"- `{k}` ({len(v)} entries): {sample}{more}{extra}")
                elif isinstance(v, list):
                    ids = []
                    for item in v[:12]:
                        if isinstance(item, dict):
                            ident = item.get("id") or item.get("code") or item.get("key") or item.get("name") or item.get("email")
                            if ident is not None:
                                ids.append(f"`{ident}`")
                    more = f" … (+{len(v) - 12})" if len(v) > 12 else ""
                    id_str = f": {', '.join(ids)}{more}" if ids else ""
                    section_lines.append(f"- `{k}` ({len(v)} items){id_str}")
                else:
                    section_lines.append(f"- `{k}`: `{json.dumps(v, ensure_ascii=False)[:80]}`")
        elif isinstance(data, list):
            section_lines.append(f"- list of {len(data)} items")
        block = "\n".join(section_lines)
        if len(block) > budget:
            lines.append("… (truncated; inspect specific files with targeted queries)")
            break
        budget -= len(block)
        lines.append(block)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def tool_examples(store: Store, digest: str | None, max_per_tool: int = 2, max_chars: int = 8000) -> str | None:
    """Compact verified call examples per agent tool extracted from accepted tasks that ran on the
    same frozen environment `digest`. Lets derive/salvage sessions see real working argument shapes
    without reading server source files or guessing via trial-and-error scripts."""
    if not digest:
        return None
    short = digest[:16]
    by_tool: dict[str, list[str]] = {}
    for key, sub in store.submissions().items():
        if sub.get("status") != "accepted" or (sub.get("environment") or "")[:16] != short:
            continue
        sol_path = store.layout.tasks / key / "solution.json"
        if not sol_path.is_file():
            continue
        try:
            steps = read_json(sol_path).get("steps") or []
        except (OSError, ValueError):
            continue
        for step in steps:
            if not isinstance(step, dict) or step.get("side", "agent") != "agent":
                continue
            tool = step.get("tool")
            if not isinstance(tool, str) or len(by_tool.get(tool, ())) >= max_per_tool:
                continue
            args_s = json.dumps(step.get("arguments") or {}, ensure_ascii=False)
            if len(args_s) > 220:
                args_s = args_s[:217] + "…"
            existing = by_tool.setdefault(tool, [])
            if args_s not in existing:
                existing.append(args_s)
    if not by_tool:
        return None
    lines = ["# Verified tool call examples (same frozen environment)", "",
             "Real passing `solution.json` calls on this environment (skip reading server code unless you need edge-case internals):", ""]
    budget = max_chars
    for tool in sorted(by_tool):
        block = f"- `{tool}`:\n" + "\n".join(f"  - `{args}`" for args in by_tool[tool])
        if len(block) > budget:
            lines.append("… (truncated)")
            break
        budget -= len(block)
        lines.append(block)
    return "\n".join(lines) + "\n"
