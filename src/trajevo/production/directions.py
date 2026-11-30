"""The desk's plan: the run's target (how many accepted tasks in all) and its directions. A direction
is guidance, not a rule: an id, a brief in the desk's own words (what to read, what to make, what it
should train, what to watch out for), its share of the target (`count`), optionally how far past its
share it may go while other directions fall short (`cap`), how many parent tasks build assignments
make for it at least (`parents`; more follow when its derivations stop working), optionally the
wiki idea it tries, optionally what it starts from in the project's library: a `world` (a
direction's world from an earlier run) and `seeds` (accepted tasks of earlier runs, handed in again
as parents and never counted), and optionally where its tasks come from at all (`source`: a
producer session writes them, the default, or `import` brings them in from a benchmark and no
producer is given the direction). How the tasks work (track, mode, tools, prompts, difficulty) is
the producer's to decide and to adjust from its reports. The desk may plan one direction, start, and
add the others as it goes: the supervisor follows every new plan at once."""
from __future__ import annotations

import re

from trajevo.core.config import ConfigError
from trajevo.core.fsutil import write_json
from trajevo.core.state import Store
from trajevo.production.library import Library, project_of

DIRECTION_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
FIELDS = ("id", "title", "brief", "count", "cap", "parents", "idea", "world", "seeds", "source")
# Where a direction's tasks come from: a producer session writes them, or `trajevo import`
# brings them in from a benchmark. An imported direction gets no producer.
SOURCES = ("producer", "import")


def whole(value: object, lowest: int = 0) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= lowest


def validate(directions: object, library: Library | None = None) -> list[dict]:
    """The directions as they are kept; with the project's `library`, the worlds and seeds they
    name must be usable."""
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
        if not whole(count):
            raise ConfigError(f"{name}: count is its share of the run's accepted tasks (0 pauses it)")
        cap = item.get("cap")
        if cap is not None and (not whole(cap) or cap < count):
            raise ConfigError(f"{name}: cap is the most accepted tasks it may take, at least its count")
        seeds = item.get("seeds") or []
        if not isinstance(seeds, list) or not all(isinstance(seed, str) and seed.startswith("task:") for seed in seeds):
            raise ConfigError(f"{name}: seeds are library tasks, as task:<name>")
        world = item.get("world")
        if world is not None and (not isinstance(world, str) or not world.startswith("world:")):
            raise ConfigError(f"{name}: world names a library world, as world:<name>")
        if library is not None:
            for ident in [*seeds, *([world] if world else [])]:
                library.usable(ident)
        source = item.get("source", "producer")
        if source not in SOURCES:
            raise ConfigError(f"{name}: source is one of {', '.join(SOURCES)}")
        parents = item.get("parents")
        lowest = 0 if seeds or source == "import" else 1
        if parents is not None and (not whole(parents, lowest) or parents > max(count, 1)):
            raise ConfigError(f"{name}: parents is how many parent tasks build assignments make at least ({lowest} to "
                              "count; 0 only when seeds give it parents)")
        title = item.get("title") or name
        if not isinstance(title, str):
            raise ConfigError(f"{name}: title is text")
        idea = item.get("idea")
        if idea is not None and (not isinstance(idea, str) or not idea.startswith("idea:")):
            raise ConfigError(f"{name}: idea names the wiki idea it tries, as idea:<slug>")
        plan.append({"id": name, "title": title.strip(), "brief": brief.strip(), "count": count,
                     **({"source": source} if source != "producer" else {}),
                     **({"cap": cap} if cap is not None else {}),
                     **({"parents": parents} if parents is not None else {}), **({"idea": idea} if idea else {}),
                     **({"world": world} if world else {}), **({"seeds": list(dict.fromkeys(seeds))} if seeds else {})})
    return plan


def plan(store: Store, content: object) -> tuple[list[dict], list[str]]:
    """Set the run's directions from `{"target": N, "directions": [...]}`. The first plan fixes the
    target; a later one may leave it out, and its shares then change how places are spread, not
    the goal. The supervisor follows the new plan at once. A direction left out keeps its tasks but
    gets no producer. A direction naming a library world gets a copy of it while it has no world of
    its own."""
    if not isinstance(content, dict) or set(content) - {"target", "directions"}:
        raise ConfigError('a plan is {"target": N, "directions": [...]}')
    target = content.get("target")
    if target is None and not store.layout.target.is_file():
        raise ConfigError("the first plan names the run's target: how many accepted tasks it wants in all")
    if target is not None and not whole(target, 1):
        raise ConfigError("target is how many accepted tasks the run wants in all")
    library = Library(project_of(store))
    checked = validate(content.get("directions"), library)  # every world and seed is usable before anything is copied
    notes = [library.use_world(store, item["id"], item["world"]) for item in checked if item.get("world")]
    if target is not None:
        write_json(store.layout.target, {"target": target})
    write_json(store.layout.directions, checked)
    return checked, notes
