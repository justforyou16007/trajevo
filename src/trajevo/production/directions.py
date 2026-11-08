"""The desk's directions: what each producer session works on. A direction is guidance, not a rule:
an id, a brief in the desk's own words (what to read, what to make, what it should train, what to
watch out for), how many accepted tasks it wants, optionally how many of them are parent tasks made
by build assignments (the rest are derived from them), and optionally the wiki idea it tries. How the tasks work (track, mode, tools,
prompts, difficulty) is the producer's to decide and to adjust from its reports."""
from __future__ import annotations

import re

from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store

DIRECTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
FIELDS = ("id", "title", "brief", "count", "parents", "idea")


def validate(directions: object) -> list[dict]:
    if isinstance(directions, dict) and "directions" in directions:
        directions = directions["directions"]
    if not isinstance(directions, list) or not directions:
        raise ConfigError('directions are a non-empty list of {"id", "title", "brief", "count"}')
    plan, ids = [], set()
    for item in directions:
        if not isinstance(item, dict):
            raise ConfigError("each direction is an object")
        if unknown := sorted(set(item) - set(FIELDS)):
            raise ConfigError(f"unknown direction fields {unknown}; a direction has {', '.join(FIELDS)}")
        name = item.get("id")
        if not isinstance(name, str) or not DIRECTION_ID.fullmatch(name) or name in ids:
            raise ConfigError("direction ids are distinct, short lowercase ASCII names")
        ids.add(name)
        brief = item.get("brief")
        if not isinstance(brief, str) or not brief.strip():
            raise ConfigError(f"{name}: a direction needs a brief")
        count = item.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ConfigError(f"{name}: count is the number of accepted tasks it wants (0 pauses it)")
        parents = item.get("parents")
        if parents is not None and (isinstance(parents, bool) or not isinstance(parents, int) or not 1 <= parents <= max(count, 1)):
            raise ConfigError(f"{name}: parents is how many of its tasks build assignments make (1 to count)")
        title = item.get("title") or name
        if not isinstance(title, str):
            raise ConfigError(f"{name}: title is text")
        idea = item.get("idea")
        if idea is not None and (not isinstance(idea, str) or not idea.startswith("idea:")):
            raise ConfigError(f"{name}: idea names the wiki idea it tries, as idea:<slug>")
        plan.append({"id": name, "title": title.strip(), "brief": brief.strip(), "count": count,
                     **({"parents": parents} if parents else {}), **({"idea": idea} if idea else {})})
    return plan


def plan(store: Store, directions: object) -> list[dict]:
    """Set the run's directions; the supervisor follows the new plan at once. A direction left out
    keeps its tasks but gets no producer."""
    checked = validate(directions)
    write_json(store.root / "directions.json", checked)
    return checked
