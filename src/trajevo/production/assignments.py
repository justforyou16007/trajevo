"""Assignments: the unit the supervisor hands out. Each producer session takes one assignment and
makes one task, in a fresh session with a deadline, so its context stays small and many run at once.

- A **build** assignment works where the desk works: it reads the reference, collects material,
  builds or extends its direction's world (the harness environment in `work/<direction>/environment/`,
  or the Harbor base image in `work/<direction>/base/`) and makes one *parent* task, which passes the
  full check against the originals. One build assignment per direction runs at a time, so the
  direction's world has one writer, until the direction has its parents (`parents` in directions.json).
- A **derive** assignment works offline on a copy of an accepted task (its parent) and the world it
  ran on, which it may not change, and turns it into a new, harder or different task. It never sees
  the reference; what it knows of it is the builders' `summary.md`, checked against the originals.

Every accepted task joins its direction's pool. The parent of a derive assignment comes from the
family used least, then the task used least, then the one nearest its root; derivations go at most
`assignments.max_depth` deep."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import time

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json
from trajevo.core.state import Store
from trajevo.production import ledger

# States that hold a place in a direction: nothing more is handed out for it than it still needs.
LIVE = ("new", "running", "blocked", "evaluating")
ENDED = ("accepted", "unfinished", "cancelled")
SUFFIX = re.compile(r"(-a\d{3,})+$")


def pool(store: Store, good: set[str] | None = None) -> dict[str, list[tuple[str, dict]]]:
    """Each direction's accepted tasks (their counted revisions, verdicts matching the ledger), oldest first."""
    found: dict[str, list[tuple[str, dict]]] = {}
    for (direction, _), (key, item) in ledger.accepted(store, good).items():
        found.setdefault(direction, []).append((key, item))
    for members in found.values():
        members.sort(key=lambda member: member[1].get("submitted_at", 0))
    return found


def accepted_by(store: Store, good: set[str] | None = None) -> set[str]:
    """Assignments whose task was accepted."""
    return {item["assignment"] for members in pool(store, good).values() for _, item in members if item.get("assignment")}


def parents_wanted(direction: dict) -> int:
    return direction.get("parents") or max(1, round(direction["count"] / 5))


def lineage(store: Store, key: str, work: dict[str, dict]) -> tuple[str, int]:
    """The accepted task a lineage started from, and how many derivations lie between."""
    depth = 0
    while True:
        made_by = work.get((store.submission(key) or {}).get("assignment") or "", {})
        if not made_by.get("parent") or depth > 100:
            return key, depth
        key, depth = made_by["parent"], depth + 1


def changed_at(store: Store, direction: str) -> float:
    """When the desk last spoke about this direction: its guidance or the plan."""
    paths = (store.workspace(direction) / "guidance.md", store.root / "directions.json")
    return max((path.stat().st_mtime for path in paths if path.is_file()), default=0)


def paused(store: Store, config: Config, direction: str) -> str | None:
    """Why a direction gets no new assignments: too many in a row ended unfinished, in the order
    they ended, since the desk last spoke about it."""
    since, streak = changed_at(store, direction), []
    ended = sorted((item for item in store.assignments().values()
                    if item["direction"] == direction and item["status"] in ("accepted", "unfinished")),
                   key=lambda item: item.get("ended_at", 0))
    for item in reversed(ended):
        if item["status"] == "accepted" or item.get("ended_at", 0) <= since:
            break
        streak.append(item)
    if len(streak) < config.budget.unfinished_assignments:
        return None
    reasons = "; ".join(f"{item['id']}: {item.get('note', 'unfinished')}" for item in streak[:3])
    return f"{len(streak)} assignments in a row ended without an accepted task ({reasons})"


def working(store: Store) -> int:
    """Sessions that hold a place under the desk's load."""
    return sum(item["status"] in ("new", "running") for item in store.assignments().values())


def plan_next(store: Store, config: Config, now: float | None = None) -> list[dict]:
    """New assignments for the places free under the desk's load, each to the direction that is
    least served so far (accepted and live assignments against what it wants), none beyond what a
    direction still needs: a build assignment while the direction wants parents and none is at
    work, otherwise a derive assignment once it has a task to derive from."""
    now = time.time() if now is None else now
    existing = store.assignments()
    free = store.load(config)["producers"] - working(store)
    if free <= 0:
        return []
    members = pool(store)
    open_ = {}
    for direction in store.directions():
        name = direction["id"]
        if paused(store, config, name):
            continue
        live = [item for item in existing.values() if item["direction"] == name and item["status"] in LIVE]
        mine = members.get(name, [])
        left = direction["count"] - len(mine) - len(live)
        if left <= 0:
            continue
        depths = {key: lineage(store, key, existing)[1] for key, _ in mine}
        parents = sum(depth == 0 for depth in depths.values())
        building = any(item["kind"] == "build" for item in live)
        derivable = [(key, item) for key, item in mine if depths[key] < config.assignments.max_depth]
        open_[name] = {"left": left, "wanted": direction["count"], "served": direction["count"] - left,
                       "handed": sum(item["direction"] == name for item in existing.values()),
                       "build": not building and parents < parents_wanted(direction),
                       # Places kept for the parents still wanted, so derivations never fill them.
                       "reserve": max(0, parents_wanted(direction) - parents - int(building)),
                       "first": parents == 0, "derivable": derivable}
    planned: list[dict] = []
    while free > 0 and open_:
        # Least served first; between equals, the one given fewer assignments so far, then plan order.
        name = min(open_, key=lambda key: (open_[key]["served"] / open_[key]["wanted"], open_[key]["handed"] / open_[key]["wanted"]))
        state = open_[name]
        if state["build"]:
            planned.append(new_assignment(store, config, name, "build", [], planned, now, first=state["first"]))
            state.update(build=False, reserve=max(0, state["reserve"] - 1))
        elif state["derivable"] and state["left"] > state["reserve"]:
            planned.append(new_assignment(store, config, name, "derive", state["derivable"], planned, now))
        else:
            del open_[name]  # waiting for its build assignment's parent
            continue
        free -= 1
        state.update(left=state["left"] - 1, served=state["served"] + 1, handed=state["handed"] + 1)
        if state["left"] == 0:
            del open_[name]
    return planned


def revisions(store: Store, assignment: str) -> int:
    """Revisions an assignment handed in that were judged (unscored ones are not counted)."""
    return sum(item.get("assignment") == assignment and item.get("status") in ("accepted", "rejected")
               for item in store.submissions().values())


def reserve_revision(store: Store, assignment: str, key: str, limit: int) -> None:
    """Count `key` among the revisions `assignment` hands in, or refuse it when the assignment has
    used them up: judged revisions, those being evaluated and those just handed in all count, under
    one lock per assignment, so revisions handed in at once cannot pass the limit together. A
    revision a service failure left unscored, or one handed in long ago that never started, does not."""
    from filelock import FileLock
    from trajevo.core.fsutil import write_json
    path = store.root / "submissions" / ".revisions" / f"{assignment}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=60):
        reserved = read_json(path) if path.is_file() else {}
        now = time.time()

        def counts(other: str, at: float) -> bool:
            item = store.submission(other)
            if item is None:
                return now - at < 1800  # handed in, its evaluation about to start
            return item.get("status") in ("accepted", "rejected", "evaluating")

        reserved = {other: at for other, at in reserved.items() if other == key or counts(other, at)}
        if key not in reserved:
            if len(reserved) >= limit:
                raise ConfigError(f"{assignment} has handed in its {limit} revisions; a new one is not evaluated")
            reserved[key] = now
        write_json(path, reserved)


def new_assignment(store: Store, config: Config, direction: str, kind: str, members: list[tuple[str, dict]],
                   planned: list[dict], now: float, first: bool = False) -> dict:
    everything = [*store.assignments().values(), *planned]
    mine = [item for item in everything if item["direction"] == direction]
    number = 1 + max((int(item["id"].rsplit("-a", 1)[1]) for item in mine), default=0)
    record = {"id": f"{direction}-a{number:03}", "direction": direction, "kind": kind, "parent": None,
              "status": "new", "created_at": now}
    record["minutes"] = config.assignments.backstop_minutes
    if kind == "derive":
        key, item = choose_parent(store, members, everything)
        record.update(parent=key, parent_task=item["task"], track=item["track"])
    return record


def choose_parent(store: Store, members: list[tuple[str, dict]], everything: list[dict]) -> tuple[str, dict]:
    """The parent of a derived assignment: from the family (tasks sharing a first ancestor) used
    least so far, then the task used least, then the one closest to its root, then the oldest; so
    derivations spread over the pool instead of growing one long chain."""
    work = {item["id"]: item for item in everything}
    uses = Counter(item["parent"] for item in everything if item.get("parent"))
    roots = {key: lineage(store, key, work) for key, _ in members}
    family = Counter()
    for item in everything:
        if item.get("parent"):
            family[lineage(store, item["parent"], work)[0]] += 1
    return min(members, key=lambda member: (family[roots[member[0]][0]], uses[member[0]], roots[member[0]][1],
                                            member[1].get("submitted_at", 0)))


def copy_name(assignment: dict) -> str:
    """The derived task's own directory name: the parent's name without earlier suffixes, then this
    assignment's number."""
    return f"{SUFFIX.sub('', assignment['parent_task'])}-{assignment['id'].rsplit('-', 1)[1]}"


def environment_for(store: Store, assignment: str | None, direction: str, task: Path) -> Path:
    """Where a harness task's environment is: the direction's world for a build assignment; for a
    derive assignment the frozen environment its parent ran on, whatever its workspace copy holds
    (a derived task never changes its world); beside `tasks/` for the desk's own tasks."""
    item = store.assignments().get(assignment or "")
    if item and item["kind"] == "build":
        return store.workspace(direction) / "environment"
    if item:
        digest = (store.submission(item["parent"]) or {}).get("environment")
        if not digest:
            raise ConfigError(f"the parent of {assignment} has no environment")
        return store.root / "environments" / digest[:16]
    return task.parent.parent / "environment"


def prepare(store: Store, assignment: dict) -> Path:
    """The assignment's workspace. A derived one starts with a copy of its parent, the environment
    the parent ran on and the parent's report and solver transcript (in `parent/`)."""
    work = store.workspace(assignment["direction"]) / assignment["id"]
    (work / "tasks").mkdir(parents=True, exist_ok=True)
    if assignment["kind"] == "derive":
        target = work / "tasks" / copy_name(assignment)
        if not target.exists():
            copy_tree(store.root / "tasks" / assignment["parent"], target)
        parent = store.submission(assignment["parent"]) or {}
        if assignment.get("track") == "harness" and parent.get("environment") and not (work / "environment").exists():
            copy_tree(store.root / "environments" / parent["environment"][:16], work / "environment")
        evidence = store.root / "evaluations" / assignment["parent"]
        (work / "parent").mkdir(exist_ok=True)
        for name in ("report.json", "solver-001.md"):
            if (evidence / name).is_file() and not (work / "parent" / name).exists():
                (work / "parent" / name).write_bytes((evidence / name).read_bytes())
    return work


def shared_text(store: Store, config: Config, direction: str, name: str, limit: int = 20000) -> tuple[str | None, str | None]:
    """A file of the direction written where the reference is read (summary.md, notes.md,
    guidance.md), for derive assignments, and why it is withheld when it repeats the originals."""
    from trajevo.production import references
    path = store.workspace(direction) / name
    if not path.is_file():
        return None, None
    text = path.read_text(encoding="utf-8", errors="replace")[-limit:]
    try:
        index = references.index(store, config)
    except ConfigError as exc:
        return None, f"it cannot be checked against the originals yet: {exc}"
    covered, first = index.closest(text)
    repeated, other = index.nearest(text)
    if max(covered, repeated) > config.leakage.max_containment or index.copied_span(text):
        return None, (f"{name} repeats the original task {first if covered >= repeated else other} "
                      f"(overlap {max(covered, repeated)}); describe the reference in your own words, never its text")
    return text, None


def shared_summary(store: Store, config: Config, direction: str) -> tuple[str | None, str | None]:
    return shared_text(store, config, direction, "summary.md")


def first_line(task: Path) -> str:
    for name in ("instruction.md", "persona.md"):
        path = task / name
        if path.is_file():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip().lstrip("#").strip()
                if line:
                    return line[:200]
    return ""


def summary(store: Store, key: str, item: dict) -> str:
    task = store.root / "tasks" / key
    mode = ""
    if (task / "task.json").is_file():
        try:
            mode = read_json(task / "task.json").get("mode", "")
        except (OSError, ValueError):
            mode = ""
    attempts = item.get("attempts") or [{}]
    calls = attempts[0].get("agent_tool_calls")
    facts = ", ".join(part for part in (item["track"], mode, f"{calls} solver tool calls" if calls is not None else "") if part)
    return f"`{item['task']}` ({facts}): {first_line(task)}"


def trouble(item: dict) -> str:
    """Why a submission was not accepted, in one line."""
    reasons = list((item.get("check") or {}).get("reasons", [])) + list((item.get("siblings") or {}).get("reasons", []))
    reasons += [f"{failed['criterion']}: {failed['explanation']}" for failed in (item.get("review") or {}).get("failed", [])]
    for name in ("oracle", "nop"):
        stage = item.get(name) or {}
        if stage.get("graded") and (stage.get("passed") != (name == "oracle")):
            reasons.append(f"{'the reference failed' if name == 'oracle' else 'doing nothing passed'}: {stage.get('problem') or stage.get('reason') or ''}")
    for attempt in item.get("attempts") or []:
        if attempt.get("graded") and not attempt.get("passed"):
            reasons.append(f"the solver failed: {attempt.get('problem') or attempt.get('reason') or ''}")
    return "; ".join(reason.strip() for reason in reasons if reason.strip())[:400] or item.get("status", "")


def claims(store: Store, direction: str) -> list[str]:
    path = store.workspace(direction) / "claims.md"
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("- ")] if path.is_file() else []


def bases(store: Store, direction: str | None = None) -> list[dict]:
    """The Harbor base images built for this run (`trajevo base build`), oldest first."""
    found = []
    for path in sorted((store.root / "bases").glob("*.json")):  # one per context and direction
        item = read_json(path)
        if direction is None or item.get("direction") == direction:
            found.append(item)
    return sorted(found, key=lambda item: item.get("built_at", 0))


async def ensure_bases(store: Store, task: Path) -> None:
    """The run's base images a Harbor task builds on are present: one removed since it was built
    is built again from its frozen context."""
    from trajevo.agents.deployment import inspect
    from trajevo.core.process import run
    known = {item["tag"]: item for item in bases(store)}
    wanted = set()
    for file in task.rglob("*Dockerfile*"):
        if file.is_file():
            for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].upper() == "FROM" and parts[1] in known:
                    wanted.add(parts[1])
    for tag in sorted(wanted):
        if await inspect(tag) is None:
            await run(["docker", "build", "-t", tag, "--label", f"trajevo.run={store.data['id']}",
                       str(store.root / "bases" / known[tag]["digest"][:12])], timeout=3600)


def render(store: Store, config: Config, assignment: dict, command: str) -> str:
    """assignment.md: what this session is to make, what exists already and how to reach the host."""
    direction = store.direction(assignment["direction"])
    work = {item["id"]: item for item in store.assignments().values()}
    members = pool(store).get(direction["id"], [])
    parents = [key for key, _ in members if lineage(store, key, work)[1] == 0]
    shared = store.workspace(direction["id"])
    settings = config.assignments
    parts = [f"# Assignment `{assignment['id']}` — direction `{direction['id']}`: {direction['title']}",
             f"Kind: **{assignment['kind']}**. One task. You may hand in **{settings.max_revisions} revisions** for "
             "evaluation (a revision a service failure left unscored does not count): submit a first version as soon "
             "as it passes `check`, and improve it from the reports. Messages from the host and the desk reach you "
             f"while you work. A session still at work after {settings.backstop_minutes:.0f} minutes is stopped.",
             f"## What the desk wants\n\n{direction['brief']}\n\nThis direction wants {direction['count']} accepted tasks, "
             f"{parents_wanted(direction)} of them parent tasks made by build assignments; {len(members)} are accepted "
             f"({len(parents)} parents)."]
    if assignment["kind"] == "build":
        parts += build_part(store, config, assignment, direction, shared, command)
    else:
        parts += derive_part(store, config, assignment, direction, command)
    if members:
        parts.append("## Accepted tasks in this direction\n\n" + "\n".join(f"- {summary(store, key, item)}" for key, item in members))
    others = [line for line in claims(store, direction["id"]) if f"[{assignment['id']}]" not in line]
    if others:
        parts.append("## Claimed by other assignments\n\n" + "\n".join(others[-20:]))
    rejected = [item for item in store.submissions().values()
                if item.get("direction") == direction["id"] and item.get("status") == "rejected"][-3:]
    if rejected:
        parts.append("## Recent rejections in this direction\n\n" + "\n".join(f"- `{item['task']}`: {trouble(item)}" for item in rejected))
    if assignment["kind"] == "build":
        guidance = shared / "guidance.md"
        if guidance.is_file():
            parts.append("## The desk's guidance\n\n" + guidance.read_text(encoding="utf-8")[-4000:])
        parts.append(
            f"## Notes\n\n`{shared / 'notes.md'}` holds what earlier assignments of this direction learned; read it. "
            f"Add what later ones should know with `{command} note \"<text>\"`.")
    else:  # what was written where the reference is read reaches a deriver checked, here
        for name, title in (("guidance.md", "The desk's guidance"), ("notes.md", "What earlier assignments learned")):
            text, _ = shared_text(store, config, direction["id"], name, 4000)
            if text:
                parts.append(f"## {title}\n\n{text}")
        parts.append(f"Add what later assignments should know with `{command} note \"<text>\"`.")
    commands = [
        f"- `{command} check tasks/<name>`: try the task without the solver (harness: `--environment <dir>` runs its selftests)",
        f"- `{command} submit tasks/<name>`: evaluate it; prints the full report when done (minutes: run it in the background)",
        f"- `{command} claim \"<text>\"` / `{command} note \"<text>\"`: share what you take on / what you learned",
        f"- `{command} status`: this direction's tasks and assignments",
        f"- `{command} blocked \"<question for the desk>\"`: when only the desk can decide; `{command} done \"<why>\"`: when you give up"]
    if assignment["kind"] == "build":
        commands.insert(2, f"- `{command} base build`: build `{shared / 'base'}` into this direction's Harbor base image; prints its tag")
    parts.append(f"## Commands\n\nRun TrajEvo as `{command}` (the run, direction and assignment are already set):\n"
                 + "\n".join(commands) + "\nWhen your task is accepted the assignment is complete and the host ends this session.")
    return "\n\n".join(parts) + "\n"


def build_part(store: Store, config: Config, assignment: dict, direction: dict, shared: Path, command: str) -> list[str]:
    inputs = "\n".join(f"- {path}" for path in store.data.get("inputs", [])) or "- (none named)"
    environment, base = shared / "environment", shared / "base"
    images = bases(store, direction["id"])
    if (environment / "environment.json").is_file():
        world = (f"This direction works on the harness track. Its environment is `{environment}`: extend it as your "
                 "parent task needs, keeping every tool earlier tasks use working as it does (each accepted task keeps "
                 "the frozen copy it ran on).")
    elif images or base.is_dir():
        world = (f"This direction works on the Harbor track. Its base image is built from `{base}`"
                 + (f"; the current one is `{images[-1]['tag']}`" if images else "")
                 + ". Extend it as your parent task needs (then `base build` again); tasks use `FROM <tag>`.")
    else:
        world = (f"This direction has no world yet: you make it. Harness track: write the environment in `{environment}`. "
                 f"Harbor track: write a Dockerfile (`FROM trajevo-runtime:24.04`) and the real material in `{base}`, "
                 f"build it with `{command} base build` and start your task's Dockerfile with `FROM <tag>`.")
    summary_text, problem = shared_summary(store, config, direction["id"])
    return [
        f"## The request this run serves\n\n{store.data['prompt']}\n\nInputs it names:\n{inputs}",
        "## Your job: the direction's world and one parent task\n\n"
        f"{world}\n\nYou are the only assignment writing it now; derive assignments work offline on copies of "
        "accepted tasks and the world they ran on, so build it for many tasks: realistic data, tools and material "
        "a range of different tasks can use. Then make one parent task of your own on it, in `tasks/<name>/`, and "
        f"claim what it is about first (`{command} claim \"<what>\"`): a part of the work no accepted task or claim "
        "covers. Parent tasks are checked against the originals in full.",
        f"## For the assignments after you\n\n`{shared / 'summary.md'}` tells derive assignments what the reference is "
        "like, since they never read it: the interaction, the tool style, how success is judged, the kinds of rules "
        "and exceptions, the language. Write or improve it in your own words; never copy original text into it."
        + (f"\n\nIt is withheld from derive assignments now: {problem}" if problem else "")
        + ("\n\nIt is missing: write it." if summary_text is None and not problem else "")
        + f"\n\nMaterial you collect goes to `{store.root / 'materials'}` with its source in `sources.md` there; look there "
          f"first. Reusable pieces (an MCP server scaffold, a shared service) go to `{store.root / 'components'}`."]


def derive_part(store: Store, config: Config, assignment: dict, direction: dict, command: str) -> list[str]:
    copy = copy_name(assignment)
    if assignment.get("track") == "harness":
        world = ("and a copy of the environment it ran on in `environment/`, to read and to try things in. Your task "
                 "is evaluated on the parent's environment as it was, so changes to the copy have no effect: vary the "
                 "task (its seed data, request or persona, reference solution and checks). If the world lacks something "
                 "a good task needs, say so with `trajevo note`; a build assignment can add it.")
    else:
        world = ("with its Dockerfile on the direction's base image. Keep the `FROM` line; add what your task needs "
                 "in the task's own `environment/`.")
    summary_text, _ = shared_summary(store, config, direction["id"])
    parts = [
        f"## Your job: derive a new task from `{assignment['parent_task']}`\n\n"
        f"Your workspace holds a copy of this accepted task in `tasks/{copy}/` {world} `parent/` has its report and "
        "the solver's transcript: read how the solver did it. Then turn the copy into a new task that teaches "
        "something the parent does not: harder (a longer flow, facts spread over more places, exceptions or "
        "distractors in the data, one more skill, a vaguer customer) or aimed at another weakness. It must not "
        "repeat the parent or any task below with new names or numbers: the host refuses a request that mostly "
        f"repeats another accepted one. Say in one line how yours differs with `{command} claim \"<how>\"`; it prints "
        "the other claims, so change course if one is too close. Keep the directory name.",
        "## You work offline\n\nEverything you need is in this workspace and below. Do not read the reference "
        "material or the run's `references/`, and do not use the network: your task is judged on its own, and "
        "whatever it has comes from its parent."]
    if summary_text:
        parts.append("## What the reference is like (from the build assignments)\n\n" + summary_text)
    return parts
