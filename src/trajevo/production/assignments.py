"""Assignments: the unit the supervisor hands out. Each producer session takes one assignment and
makes one task, in a fresh session with a deadline, so its context stays small and many run at once.

- A **build** assignment works where the desk works: it reads the reference, collects material,
  builds or extends its direction's world (the harness environment in `work/<direction>/environment/`,
  or the Harbor base image in `work/<direction>/base/`) and makes one *parent* task, which passes the
  full check against the originals. One build assignment per direction runs at a time, so the
  direction's world has one writer: while the direction has fewer parents than it wants
  (`parents`), while it has nothing to derive from, and whenever its derivations stop working.
- A **derive** assignment works offline on a copy of an accepted task (its parent) and the world it
  ran on, which it may not change, and turns it into a new, harder or different task. It never sees
  the reference; what it knows of it is the builders' `summary.md`, checked against the originals.
  Derivation starts with the first accepted task and runs beside the direction's build.
- An **adopt** assignment works offline on a copy of a seed, a task an earlier run accepted, from
  the project's library (`seeds` in directions.json), with the environment it ran on: it brings
  both up to date where TrajEvo changed and hands the task in again. Accepted, the seed is a parent
  to derive from, but it is not counted among the run's tasks nor exported: it is not new work.

Places follow what works. The run wants its target; a direction's `count` is its share. A direction
whose derivations keep failing is *saturated*: its derives wait for a new parent. One whose builds
keep failing is *paused* for the desk. What they leave goes to the directions that produce, up to
their `cap`.

Every accepted task joins its direction's pool. The parent of a derive assignment comes from the
family used least, then the task used least, then the one nearest its root; derivations go at most
`assignments.max_depth` deep."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
import time

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json, write_text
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


def made(store: Store, members: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
    """The accepted tasks this run made, which count towards its directions; seeds (marked `seed`
    when handed in) do not, nor tasks the model's pass rate leaves out (marked `uncounted`)."""
    return [(key, item) for key, item in members if not item.get("seed") and not item.get("uncounted")]


def parents_wanted(direction: dict) -> int:
    """Parent tasks the direction's build assignments make; seeds come on top."""
    return direction["parents"] if direction.get("parents") is not None else max(1, round(direction["count"] / 5))


def lineage(store: Store, key: str, work: dict[str, dict], subs: dict[str, dict] | None = None) -> tuple[str, int]:
    """The accepted task a lineage started from, and how many derivations lie between (`subs`: the
    run's submissions, when the caller has read them)."""
    depth = 0
    while True:
        item = subs.get(key) if subs is not None else store.submission(key)
        made_by = work.get((item or {}).get("assignment") or "", {})
        if not made_by.get("parent") or depth > 100:
            return key, depth
        key, depth = made_by["parent"], depth + 1


def family_descendants(store: Store, members: list[tuple[str, dict]], existing: dict[str, dict],
                       subs: dict[str, dict], planned: list[dict] | None = None) -> Counter:
    """Count total descendants (all depths combined) per root parent family: accepted descendants in
    `members` plus live/planned derive (and salvage-of-derive) assignments."""
    counts: Counter = Counter()
    for key, _ in members:
        root, depth = lineage(store, key, existing, subs)
        if depth > 0:
            counts[root] += 1
    for item in (*existing.values(), *(planned or ())):
        if item.get("status") in LIVE and item.get("parent") and item.get("kind") in ("derive", "salvage"):
            root, _ = lineage(store, item["parent"], existing, subs)
            counts[root] += 1
    return counts


def changed_at(store: Store, direction: str) -> float:
    """When the desk last spoke about this direction: its guidance or the plan."""
    paths = (store.workspace(direction) / "guidance.md", store.layout.directions)
    return max((path.stat().st_mtime for path in paths if path.is_file()), default=0)


def cap(direction: dict, config: Config) -> int:
    """The most accepted tasks a direction may take while others fall short of their shares."""
    if direction.get("cap") is not None:
        return direction["cap"]
    return math.ceil(direction["count"] * config.assignments.over_share)


def failing(store: Store, direction: str, kind: str, since: float) -> list[dict]:
    """The `kind` assignments of a direction that ended without an accepted task, in a row up to
    now, in the order they ended, and none ended before `since`."""
    ended = sorted((item for item in store.assignments().values()
                    if item["direction"] == direction and item["kind"] == kind and item["status"] in ("accepted", "unfinished")),
                   key=lambda item: item.get("ended_at", 0))
    streak = []
    for item in reversed(ended):
        if item["status"] == "accepted" or item.get("ended_at", 0) <= since:
            break
        streak.append(item)
    return streak


def paused(store: Store, config: Config, direction: str) -> str | None:
    """Why a direction gets no new assignments: its build assignments failed several times in a row
    since the desk last spoke about it, so its world or its brief needs the desk."""
    # A build whose task was accepted but did not count still made a parent to derive from.
    streak = [item for item in failing(store, direction, "build", changed_at(store, direction))
              if not produced(store, item["id"])]
    if len(streak) < config.budget.unfinished_assignments:
        return None
    reasons = "; ".join(f"{item['id']}: {item.get('note', 'unfinished')}" for item in streak[:3])
    return f"{len(streak)} build assignments in a row ended without an accepted task ({reasons})"


def saturated(store: Store, config: Config, direction: str, members: list[tuple[str, dict]] | None = None,
              subs: dict[str, dict] | None = None) -> str | None:
    """Why a direction's derivations stopped working, if they did: several derive assignments in a
    row ended without an accepted task since its newest parent (or since the desk last spoke about
    it). Its derives then wait and a build assignment makes a new parent."""
    work = store.assignments()
    subs = store.submissions() if subs is None else subs
    members = pool(store).get(direction, []) if members is None else members
    newest = max((item.get("finished_at", item.get("submitted_at", 0)) for key, item in members
                  if lineage(store, key, work, subs)[1] == 0), default=0)
    streak = failing(store, direction, "derive", max(newest, changed_at(store, direction)))
    if len(streak) < config.assignments.saturation:
        return None
    names = {item["id"] for item in streak}
    repeats = sum(not (sub.get("siblings") or {}).get("passed", True) for sub in subs.values()
                  if sub.get("assignment") in names)
    return (f"{len(streak)} derive assignments in a row ended without an accepted task"
            + (f", {repeats} of their revisions refused for repeating an accepted task" if repeats else ""))


def working(store: Store) -> int:
    """Sessions that hold a place under the desk's load."""
    return sum(item["status"] in ("new", "running") for item in store.assignments().values())


def seeds_waiting(store: Store, direction: dict) -> list[str]:
    """The direction's seeds no adopt assignment has taken: none at work on it, none accepted, and
    none ended without it since the desk last spoke about the direction (then it is tried again).
    A seed retired since it was planned is left out."""
    from trajevo.production.library import Library, project_of
    since = changed_at(store, direction["id"])
    taken = set()
    for item in store.assignments().values():
        if item["kind"] == "adopt" and item["direction"] == direction["id"]:
            if item["status"] in (*LIVE, "accepted") or item.get("ended_at", 0) > since:
                taken.add(item["seed"])
    waiting = [seed for seed in direction.get("seeds", []) if seed not in taken]
    if not waiting:
        return []
    library = Library(project_of(store))

    def usable(seed: str) -> bool:
        try:
            library.usable(seed)
            return True
        except ConfigError:
            return False
    return [seed for seed in waiting if usable(seed)]


def salvageable(store: Store, direction: str, existing: dict[str, dict], subs: dict[str, dict]) -> list[tuple[str, dict]]:
    """Unfinished assignments of `direction` worth one short fresh-context rescue: their last
    evaluated revision already passed `oracle` (and failed `nop`), passed copy/sibling checks, is
    not already accepted or claimed by another salvage assignment, and has its frozen task on disk.
    Returns `(source_assignment_id, last_submission)` newest first."""
    already = {item.get("salvage_from") for item in existing.values() if item.get("salvage_from")}
    accepted_tasks = {(item.get("direction"), item.get("task")) for item in subs.values() if item.get("status") == "accepted"}
    by_asgn: dict[str, list[dict]] = {}
    for key, sub in subs.items():
        if sub.get("direction") == direction and (asgn := sub.get("assignment")):
            by_asgn.setdefault(asgn, []).append({**sub, "key": key})
    found: list[tuple[float, str, dict]] = []
    for aid, item in existing.items():
        if item.get("direction") != direction or item.get("status") != "unfinished":
            continue
        if item.get("kind") not in ("build", "derive") or aid in already:
            continue
        revs = sorted((s for s in by_asgn.get(aid, []) if s.get("status") == "rejected"),
                      key=lambda s: s.get("submitted_at", 0))
        if not revs:
            continue
        last = revs[-1]
        if (direction, last.get("task")) in accepted_tasks:
            continue
        if not (store.layout.tasks / last["key"]).is_dir():
            continue
        if not (last.get("check") or {}).get("passed", True) or not (last.get("siblings") or {}).get("passed", True):
            continue
        oracle = last.get("oracle") or {}
        nop = last.get("nop") or {}
        if not (oracle.get("graded") and oracle.get("passed") and nop.get("graded") and not nop.get("passed")):
            continue
        found.append((item.get("ended_at") or last.get("finished_at") or 0, aid, last))
    found.sort(key=lambda row: row[0], reverse=True)
    return [(aid, sub) for _, aid, sub in found]


def plan_next(store: Store, config: Config, now: float | None = None, free: int | None = None,
              members: dict[str, list[tuple[str, dict]]] | None = None) -> list[dict]:
    """New assignments for the places free under the desk's load (or `free` places), none beyond
    the run's target. Directions below their share come first, least served first; when every
    direction that can go on has its share, the others take what the stalled ones leave, up to
    their cap. Within a direction: an adopt assignment for each seed first; a salvage assignment
    when an earlier unfinished task already passed oracle; a derive assignment whenever it has a
    task to derive from and its derivations work; one build assignment at a time while it has fewer
    parents than it wants (outside the final 5% tail window), its derivations stopped working
    (saturated) or it has nothing to derive from."""
    from trajevo.production.reuse import pending
    now = time.time() if now is None else now
    existing = store.assignments()
    free = store.load(config)["producers"] - working(store) if free is None else free
    if free <= 0:
        return []
    members = pool(store) if members is None else members
    subs = store.submissions()
    live_all = [item for item in existing.values() if item["status"] in LIVE and item["kind"] != "adopt"]
    waiting = {direction["id"]: pending(store, direction["id"]) for direction in store.directions()}
    target = store.target()
    left = target - sum(len(made(store, items)) for items in members.values()) - len(live_all) - sum(waiting.values())
    tail_window = max(1, round(target * 0.05)) if target > 0 else 0
    open_ = {}
    for direction in store.directions():
        name = direction["id"]
        if direction["count"] == 0 or paused(store, config, name):
            continue
        live = [item for item in live_all if item["direction"] == name]
        mine = members.get(name, [])
        own = made(store, mine)
        room = cap(direction, config) - len(own) - len(live) - waiting[name]
        seeds = seeds_waiting(store, direction)
        if room <= 0 and not seeds:
            continue
        lineages = {key: lineage(store, key, existing, subs) for key, _ in mine}
        depths = {key: depth for key, (_, depth) in lineages.items()}
        fam_limit = config.assignments.max_family_descendants
        fam_counts = family_descendants(store, mine, existing, subs)
        parents = sum(depths[key] == 0 for key, _ in own)
        adopting = bool(seeds) or any(item["kind"] == "adopt" and item["direction"] == name and item["status"] in LIVE
                                      for item in existing.values())
        stalled = saturated(store, config, name, mine, subs)
        dropped = set(store.data.get("dropped_parents", []))  # the desk ended derivation from them
        derivable = [] if stalled else [
            (key, item) for key, item in mine
            if depths[key] < config.assignments.max_depth
            and key not in dropped
            and (fam_limit is None or fam_counts[lineages[key][0]] < fam_limit)
        ]
        salvage = salvageable(store, name, existing, subs) if config.assignments.salvage_enabled else []
        building = any(item["kind"] == "build" for item in live)
        mine_all = sorted((item for item in existing.values()
                           if item["direction"] == name and item["kind"] in ("build", "derive")),
                          key=lambda item: item.get("created_at", 0))
        # Outside the final 5% tail (and while the direction still has room for descendants),
        # keep building up to `parents_wanted`; in the tail, prefer fast derives/salvages unless
        # the direction is saturated or has nothing to derive from.
        want_parents = parents < parents_wanted(direction) and left > tail_window and room > 1
        open_[name] = {"room": room, "share": direction["count"], "served": len(own) + len(live) + waiting[name], "seeds": seeds,
                       "busy": len(live), "derivable": derivable, "salvage": salvage,
                       "lineages": lineages, "fam_counts": fam_counts,
                       "last": mine_all[-1]["kind"] if mine_all else None,
                       "handed": sum(item["direction"] == name for item in existing.values()),
                       "build": not building and (want_parents or bool(stalled) or (not derivable and not adopting))}
    planned: list[dict] = []
    while free > 0 and open_:
        def order(key: str) -> tuple:
            # Below its share first, then least served, then given fewer assignments so far, then plan order.
            state = open_[key]
            return (state["served"] >= state["share"], state["served"] / state["share"], state["handed"] / state["share"])
        name = min(open_, key=order)
        state = open_[name]
        state["handed"] += 1
        if state["seeds"]:
            planned.append(new_assignment(store, config, name, "adopt", [], planned, now, seed=state["seeds"].pop(0), subs=subs))
            free -= 1
            continue
        if left <= 0 or state["room"] <= 0:
            del open_[name]
            continue
        if state["salvage"]:
            src_asgn, src_sub = state["salvage"].pop(0)
            planned.append(new_assignment(store, config, name, "salvage", [], planned, now,
                                          salvage=(src_asgn, src_sub), subs=subs))
        # A wanted build goes after a derive: beside one at work, or next after the last one handed
        # out, so a direction on few places alternates instead of only deriving.
        elif state["build"] and (not state["derivable"] or state["busy"] or state["last"] == "derive"):
            planned.append(new_assignment(store, config, name, "build", [], planned, now, subs=subs))
            state.update(build=False, last="build")
        elif state["derivable"]:
            created = new_assignment(store, config, name, "derive", state["derivable"], planned, now, subs=subs)
            planned.append(created)
            state["last"] = "derive"
            fam_limit = config.assignments.max_family_descendants
            if fam_limit is not None:
                root = state["lineages"][created["parent"]][0]
                state["fam_counts"][root] += 1
                if state["fam_counts"][root] >= fam_limit:
                    state["derivable"] = [(k, it) for k, it in state["derivable"] if state["lineages"][k][0] != root]
                    if not state["derivable"] and not any(item["kind"] == "build" and item["direction"] == name for item in (*live_all, *planned)):
                        state["build"] = True
        else:
            del open_[name]  # waiting for a parent: its build assignment is at work
            continue
        free, left = free - 1, left - 1
        state.update(room=state["room"] - 1, served=state["served"] + 1, busy=state["busy"] + 1)
    return planned


def revisions(store: Store, assignment: str, subs: dict[str, dict] | None = None) -> int:
    """Revisions an assignment handed in that were judged (unscored ones are not counted)."""
    return sum(item.get("assignment") == assignment and item.get("status") in ("accepted", "rejected")
               for item in (store.submissions() if subs is None else subs).values())


def revision_limit(item: dict, config: Config) -> int:
    """The evaluated revisions an assignment may hand in: the setting, and what the desk granted."""
    base = config.assignments.salvage_max_revisions if item.get("kind") == "salvage" else config.assignments.max_revisions
    return base + item.get("granted", 0)


NEAR_MISS = 0.8  # partial credit at which a task the solver failed is worth another revision


def near_miss(store: Store, assignment: str) -> str | None:
    """Why the assignment's last judged revision is worth one more, if it is: only the solver
    failed it, and it came close (partial credit at least NEAR_MISS) or ran out of tool calls,
    which a shorter task fixes; or it was accepted but did not count by the model's pass rate,
    which a harder (or an easier) version fixes."""
    mine = sorted((item for item in store.submissions().values()
                   if item.get("assignment") == assignment and item.get("status") in ("accepted", "rejected")),
                  key=lambda item: item.get("submitted_at", 0))
    if not mine:
        return None
    last = mine[-1]
    if last.get("status") == "accepted":
        return f"it was accepted but does not count: {last['uncounted']}" if last.get("uncounted") else None
    review = last.get("review") or {}
    if (not (last.get("check") or {}).get("passed", True) or not (last.get("siblings") or {}).get("passed", True)
            or (review.get("graded") and not review.get("passed")) or not (last.get("oracle") or {}).get("passed", True)
            or (last.get("nop") or {}).get("passed")):
        return None
    attempts = last.get("attempts") or []
    credit = max(((attempt.get("rewards") or {}).get("partial_credit") or 0 for attempt in attempts), default=0)
    if credit >= NEAR_MISS:
        return f"the solver came close (partial credit {credit:.2f})"
    if any(attempt.get("stop_reason") == "tool_budget" for attempt in attempts):
        return "the solver ran out of tool calls"
    return None


def retry_advice(store: Store, assignment: str) -> str:
    """What one more revision should change, by how the last judged one fared."""
    mine = sorted((item for item in store.submissions().values()
                   if item.get("assignment") == assignment and item.get("status") in ("accepted", "rejected")),
                  key=lambda item: item.get("submitted_at", 0))
    last = mine[-1] if mine else {}
    verdict = (last.get("difficulty") or {}).get("verdict") if last.get("uncounted") else None
    if verdict == "too_easy":
        return ("Your task was accepted but the model already solves it most of the time, so it does not count. You get "
                "one more revision: make it harder where the transcripts show the work came easy, under the same name.")
    if verdict == "too_hard":
        return ("Your task was accepted but the model rarely solves it, so it does not count. You get one more revision: "
                "make it easier where the failing transcripts show it went wrong, without saying how to solve it; submit "
                "it under the same name.")
    return ("Your revision came close, so you get one more. Read its report, fix what failed "
            "(make the task shorter or clearer rather than adding to it) and submit again.")


def produced(store: Store, assignment: str) -> bool:
    """Whether an assignment's task was accepted, counted or not: a build that made a parent did not fail."""
    return any(item.get("assignment") == assignment and item.get("status") == "accepted"
               for item in store.submissions().values())


def decision_path(store: Store, assignment: str) -> Path:
    """Where `trajevo end` leaves the desk's decision to end an assignment, for the supervisor."""
    return store.layout.decisions / f"{assignment}.json"


def reserve_revision(store: Store, assignment: str, key: str, limit: int) -> None:
    """Count `key` among the revisions `assignment` hands in, or refuse it when the assignment has
    used them up: judged revisions, those being evaluated and those just handed in all count, under
    one lock per assignment, so revisions handed in at once cannot pass the limit together. A
    revision a service failure left unscored, or one handed in long ago that never started, does not."""
    from filelock import FileLock
    from trajevo.core.fsutil import write_json
    path = store.layout.private / "revisions" / f"{assignment}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(store.layout.lock(f"revisions-{assignment}")), timeout=60):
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
                   planned: list[dict], now: float, seed: str | None = None,
                   salvage: tuple[str, dict] | None = None, subs: dict[str, dict] | None = None) -> dict:
    everything = [*store.assignments().values(), *planned]
    mine = [item for item in everything if item["direction"] == direction]
    number = 1 + max((int(item["id"].rsplit("-a", 1)[1]) for item in mine), default=0)
    record = {"id": f"{direction}-a{number:03}", "direction": direction, "kind": kind, "parent": None,
              "status": "new", "created_at": now}
    record["minutes"] = config.assignments.salvage_backstop_minutes if kind == "salvage" else config.assignments.backstop_minutes
    if kind == "derive":
        key, item = choose_parent(store, members, everything, subs)
        record.update(parent=key, parent_task=item["task"], track=item["track"])
    if kind == "adopt":
        from trajevo.production.library import Library, project_of
        item = Library(project_of(store)).item(seed)
        record.update(seed=seed, seed_task=item["task"], track=item["track"])
    if kind == "salvage" and salvage is not None:
        src_asgn, src_sub = salvage
        origin = store.assignments().get(src_asgn) or {}
        record.update(salvage_from=src_asgn, salvage_key=src_sub["key"], salvage_task=src_sub["task"],
                      parent=origin.get("parent"), parent_task=origin.get("parent_task"),
                      track=src_sub["track"], environment=src_sub.get("environment"))
    return record


BLOATED_VERIFIER_BYTES = 35_000  # parents with oversized hand-hashed verifiers get soft-penalized in selection


def choose_parent(store: Store, members: list[tuple[str, dict]], everything: list[dict],
                  subs: dict[str, dict] | None = None) -> tuple[str, dict]:
    """The parent of a derived assignment: balanced fan-out + depth progression.
    Ordered by (family uses, depth + effective_uses, depth, submitted_at) so a fresh root naturally
    fans out 2-3 siblings before climbing deeper instead of degenerating into a 1->1->1 chain,
    while still softening parents with unfinished derivations or bloated (>35 KB) verifiers."""
    work = {item["id"]: item for item in everything}
    uses = Counter(item["parent"] for item in everything if item.get("parent") and item.get("kind") == "derive")
    unfinished = Counter(item["parent"] for item in everything
                         if item.get("parent") and item.get("kind") == "derive" and item.get("status") == "unfinished")
    subs = store.submissions() if subs is None else subs
    roots = {key: lineage(store, key, work, subs) for key, _ in members}
    family = Counter()
    for item in everything:
        if item.get("parent") and item.get("kind") == "derive":
            family[lineage(store, item["parent"], work, subs)[0]] += 1

    def bloat_penalty(key: str) -> int:
        vp = store.layout.tasks / key / "tests" / "verify.py"
        try:
            return 1 if vp.is_file() and vp.stat().st_size > BLOATED_VERIFIER_BYTES else 0
        except OSError:
            return 0

    return min(members, key=lambda member: (
        family[roots[member[0]][0]],
        roots[member[0]][1] + uses[member[0]] + unfinished[member[0]] + bloat_penalty(member[0]),
        roots[member[0]][1],
        member[1].get("submitted_at", 0),
    ))


def copy_name(assignment: dict) -> str:
    """The derived task's own directory name: the parent's name without earlier suffixes, then this
    assignment's number."""
    return f"{SUFFIX.sub('', assignment['parent_task'])}-{assignment['id'].rsplit('-', 1)[1]}"


def environment_for(store: Store, assignment: str | None, direction: str, task: Path) -> Path:
    """Where a harness task's environment is: the direction's world for a build assignment; for a
    derive assignment the frozen environment its parent ran on, whatever its workspace copy holds
    (a derived task never changes its world); for a salvage assignment the frozen environment its
    unfinished revision ran on; for an adopt assignment the seed's environment in its own
    workspace, which it brings up to date; beside `tasks/` for the desk's own tasks."""
    item = store.assignments().get(assignment or "")
    if item and item["kind"] == "build":
        return store.workspace(direction) / "environment"
    if item and item["kind"] == "adopt":
        return store.assignment_dir(item["id"]) / "environment"
    if item and item["kind"] == "salvage":
        digest = item.get("environment") or (store.submission(item.get("salvage_key") or "") or {}).get("environment")
        if not digest:
            raise ConfigError(f"the salvaged revision of {assignment} has no environment")
        return store.layout.environments / digest[:16]
    if item:
        digest = (store.submission(item["parent"]) or {}).get("environment")
        if not digest:
            raise ConfigError(f"the parent of {assignment} has no environment")
        return store.layout.environments / digest[:16]
    return task.parent.parent / "environment"


def prepare(store: Store, assignment: dict) -> Path:
    """The assignment's workspace. A derived one starts with a copy of its parent, the environment
    the parent ran on and the parent's report and solver transcript (in `parent/`); a salvage one
    starts with the frozen unfinished revision and its last evaluation report (`earlier/`); an
    adopted one with a copy of its seed and the environment it ran on (`library.Library.adopt`)."""
    work = store.workspace(assignment["direction"]) / assignment["id"]
    (work / "tasks").mkdir(parents=True, exist_ok=True)
    if assignment["kind"] == "adopt":
        from trajevo.production.library import Library, project_of
        Library(project_of(store)).adopt(store, assignment, work)
    if assignment["kind"] == "salvage":
        src_key = assignment["salvage_key"]
        target = work / "tasks" / assignment["salvage_task"]
        if not target.exists():
            copy_tree(store.layout.tasks / src_key, target)
        src_sub = store.submission(src_key) or {}
        digest = assignment.get("environment") or src_sub.get("environment")
        if assignment.get("track") == "harness" and digest and not (work / "environment").exists():
            copy_tree(store.layout.environments / digest[:16], work / "environment")
        evidence = store.layout.evaluations / src_key
        (work / "earlier").mkdir(exist_ok=True)
        for name in ("report.json", "solver-001.md", "solver-002.md", "solver-003.md"):
            if (evidence / name).is_file() and not (work / "earlier" / name).exists():
                (work / "earlier" / name).write_bytes((evidence / name).read_bytes())
        from trajevo.production.parent import solver_summary, tool_examples, world_index
        if not (work / "earlier" / "solver-summary.md").exists():
            if summary_md := solver_summary(evidence, src_sub):
                write_text(work / "earlier" / "solver-summary.md", summary_md)
        if assignment.get("track") == "harness" and (work / "environment").is_dir():
            if not (work / "earlier" / "world-index.md").exists() and (idx_md := world_index(work / "environment")):
                write_text(work / "earlier" / "world-index.md", idx_md)
            if not (work / "earlier" / "tool-examples.md").exists() and (ex_md := tool_examples(store, digest)):
                write_text(work / "earlier" / "tool-examples.md", ex_md)
    if assignment["kind"] == "derive":
        target = work / "tasks" / copy_name(assignment)
        if not target.exists():
            copy_tree(store.layout.tasks / assignment["parent"], target)
        parent = store.submission(assignment["parent"]) or {}
        if assignment.get("track") == "harness" and parent.get("environment") and not (work / "environment").exists():
            copy_tree(store.layout.environments / parent["environment"][:16], work / "environment")
        evidence = store.layout.evaluations / assignment["parent"]
        (work / "parent").mkdir(exist_ok=True)
        for name in ("report.json", "solver-001.md"):
            if (evidence / name).is_file() and not (work / "parent" / name).exists():
                (work / "parent" / name).write_bytes((evidence / name).read_bytes())
        from trajevo.production.parent import solver_summary, tool_examples, world_index
        if not (work / "parent" / "solver-summary.md").exists():
            if summary_md := solver_summary(evidence, parent):
                write_text(work / "parent" / "solver-summary.md", summary_md)
        if assignment.get("track") == "harness" and (work / "environment").is_dir():
            if not (work / "parent" / "world-index.md").exists() and (idx_md := world_index(work / "environment")):
                write_text(work / "parent" / "world-index.md", idx_md)
            if not (work / "parent" / "tool-examples.md").exists() and (ex_md := tool_examples(store, parent.get("environment"))):
                write_text(work / "parent" / "tool-examples.md", ex_md)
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
    task = store.layout.tasks / key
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
    for path in sorted(store.layout.bases.glob("*.json")):  # one per context and direction
        item = read_json(path)
        if direction is None or item.get("direction") == direction:
            found.append(item)
    return sorted(found, key=lambda item: item.get("built_at", 0))


async def ensure_bases(store: Store, task: Path) -> None:
    """The run's base images a Harbor task builds on are present: one removed since it was built
    is built again from its frozen context."""
    from trajevo.agents.deployment import inspect
    from trajevo.core.process import run
    from trajevo.production.library import run_bases
    for record in run_bases(store, task):
        if await inspect(record["tag"]) is None:
            await run(["docker", "build", "-t", record["tag"], "--label", f"trajevo.run={store.data['id']}",
                       str(store.layout.bases / record["digest"][:12])], timeout=3600)


SHOWN_TASKS = 30  # accepted tasks listed on an assignment's page; `status` lists every one
CLAIM_CHARS = 300  # of each claim on the page; claims.md holds them whole


def render(store: Store, config: Config, assignment: dict, command: str) -> str:
    """assignment.md: what this session is to make, what exists already and how to reach the host."""
    direction = store.direction(assignment["direction"])
    work = {item["id"]: item for item in store.assignments().values()}
    members = pool(store).get(direction["id"], [])
    own = made(store, members)
    parents = [key for key, _ in own if lineage(store, key, work)[1] == 0]
    seeds = len(members) - len(own)
    shared = store.workspace(direction["id"])
    settings = config.assignments
    limit = revision_limit(assignment, config)
    backstop = assignment.get("minutes", settings.backstop_minutes)
    parts = [f"# Assignment `{assignment['id']}` — direction `{direction['id']}`: {direction['title']}",
             f"Kind: **{assignment['kind']}**. One task. You may hand in **{limit} revisions** for "
             "evaluation (a revision a service failure left unscored does not count): submit a first version as soon "
             "as it passes `check`, and improve it from the reports. Messages from the host and the desk reach you "
             f"while you work. A session still at work after {backstop:.0f} minutes is stopped.",
             f"## What the desk wants\n\n{direction['brief']}\n\nThis direction's share is {direction['count']} of the run's "
             f"{store.target()} accepted tasks; build assignments make at least {parents_wanted(direction)} parent tasks for "
             f"it and the rest are derived. {len(own)} are accepted ({len(parents)} parents)"
             + (f", and {seeds} seeds from earlier runs to derive from." if seeds else ".")]
    parts.append("A harness task's `reasoning_effort` (task.json) takes the levels this run's model has: "
                 + ", ".join(f"`{level}`" for level in config.harness.effort_levels()) + "; left out, the model's default.")
    if assignment["kind"] == "build":
        parts += build_part(store, config, assignment, direction, shared, command)
    elif assignment["kind"] == "adopt":
        parts += adopt_part(store, assignment, command)
    elif assignment["kind"] == "salvage":
        parts += salvage_part(store, assignment, command)
    else:
        parts += derive_part(store, config, assignment, direction, command)
    if members:
        shown = members[-SHOWN_TASKS:]
        parts.append("## Accepted tasks in this direction\n\n" + "\n".join(f"- {summary(store, key, item)}" for key, item in shown)
                     + (f"\n\nThe newest {len(shown)} of {len(members)}; `{command} status` lists them all." if len(members) > len(shown) else ""))
    others = [line for line in claims(store, direction["id"]) if f"[{assignment['id']}]" not in line]
    if others:
        parts.append("## Claimed by other assignments\n\n" + "\n".join(line if len(line) <= CLAIM_CHARS else line[:CLAIM_CHARS] + " …"
                                                                     for line in others[-20:])
                     + f"\n\nEvery claim in full: `{shared / 'claims.md'}`.")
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
        f"- `{command} check tasks/<name>`: fast self-test (replay + nop; `--replay-only` for quick replay diff, run `--ablate` once right before your first submit on harness tasks, `--environment <dir>` for selftests)",
        f"- `{command} submit tasks/<name>`: evaluate it; prints the full report when done (minutes: run it in the background)",
        f"- `{command} claim \"<text>\"` / `{command} claim --check \"<idea>\"` / `{command} note \"<text>\"`: register or search claims / share what you learned",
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
    covered = coverage_line(store, direction["id"])
    return [
        f"## The request this run serves\n\n{store.data['prompt']}\n\nInputs it names:\n{inputs}",
        "## Your job: the direction's world and one parent task\n\n"
        f"{world}{library_note(store, direction)}\n\nYou are the only assignment writing it now; derive assignments work "
        "offline on copies of accepted tasks and the world they ran on, so build it for many tasks: realistic data, tools "
        "and material a range of different tasks can use. Then make one parent task of your own on it, in `tasks/<name>/`, "
        f"and claim what it is about first (`{command} claim \"<what>\"`): a part of the work no accepted task or claim "
        "covers. Parent tasks are checked against the originals in full."
        + (f"\n\n{covered} A parent task on tools no task uses yet widens what the direction trains." if covered else ""),
        f"## For the assignments after you\n\n`{shared / 'summary.md'}` tells derive assignments what the reference is "
        "like, since they never read it: the interaction, the tool style, how success is judged, the kinds of rules "
        "and exceptions, the language. Write or improve it in your own words; never copy original text into it."
        + (f"\n\nIt is withheld from derive assignments now: {problem}" if problem else "")
        + ("\n\nIt is missing: write it." if summary_text is None and not problem else "")
        + f"\n\nMaterial you collect goes to `{store.layout.materials}` with its source in `sources.md` there; look there "
          f"first. Reusable pieces (an MCP server scaffold, a shared service) go to `{store.layout.components}`."]


def derive_part(store: Store, config: Config, assignment: dict, direction: dict, command: str) -> list[str]:
    copy = copy_name(assignment)
    if assignment.get("track") == "harness":
        world = ("and a copy of the environment it ran on in `environment/`, to read and to try things in. Your task "
                 "is evaluated on the parent's environment as it was, so changes to the copy have no effect: vary the "
                 "task (its seed data, request or persona, reference solution and checks). If the world lacks something "
                 "a good task needs, say so with `trajevo note`; a build assignment can add it.")
        aim = ("\n\nThis track trains calling the world's tools, so say in your claim which tool-use skill your task adds "
               "(the derive skill lists them). " + (coverage_line(store, direction["id"]) or ""))
    else:
        world = ("with its Dockerfile on the direction's base image. Keep the `FROM` line; add what your task needs "
                 "in the task's own `environment/`.")
        aim = ""
    summary_text, _ = shared_summary(store, config, direction["id"])
    parts = [
        f"## Your job: derive a new task from `{assignment['parent_task']}`\n\n"
        f"Your workspace holds a copy of this accepted task in `tasks/{copy}/` {world} `parent/` has its report and "
        "the solver's transcript: read how the solver did it. Then turn the copy into a new task that teaches "
        "something the parent does not: harder (a longer flow, facts spread over more places, exceptions or "
        "distractors in the data, one more skill, a vaguer customer) or aimed at another weakness. It must not "
        "repeat the parent or any task below with new names or numbers: the host refuses a request that mostly "
        f"repeats another accepted one. Say in one line how yours differs with `{command} claim \"<how>\"`; it prints "
        "the other claims, so change course if one is too close. Keep the directory name." + aim.rstrip(),
        "## You work offline\n\nEverything you need is in this workspace and below. Do not read the reference "
        "material or the run's `references/`, and do not use the network: your task is judged on its own, and "
        "whatever it has comes from its parent."]
    parts += parent_part(store, assignment, copy)
    if summary_text:  # read once, in the workspace: the page is read again after every compaction
        work = store.workspace(direction["id"]) / assignment["id"]
        write_text(work / "reference.md", "# What the reference is like (from the build assignments)\n\n" + summary_text)
        parts.append("## What the reference is like\n\nThe build assignments described the reference tasks in "
                     "`reference.md` here: the interaction, the tool style, how success is judged, the kinds of rules and "
                     "exceptions, the language. Read it before you change the task.")
    return parts


def parent_part(store: Store, assignment: dict, copy: str) -> list[str]:
    """The parent as the page shows it: how it fared, its files and the tools its world offers,
    so the session reads them here rather than one file at a time."""
    from trajevo.production.parent import parent_files, tool_list, tool_names, workspace_tree
    work = store.workspace(assignment["direction"]) / assignment["id"]
    parent = store.submission(assignment["parent"]) or {}
    attempts = parent.get("attempts") or [{}]
    summary_hint = ("Read `parent/solver-summary.md` first (compact action list); only open slices of "
                    "`parent/solver-001.md` if you need an exact tool output."
                    if (work / "parent" / "solver-summary.md").is_file()
                    else "its transcript is `parent/solver-001.md` (read it for where the solver hesitated).")
    world_hint = (" `parent/world-index.md` indexes the environment's base JSON tables and sample IDs so you need not scan `environment/base/` file by file."
                  if (work / "parent" / "world-index.md").is_file() else "")
    examples_hint = (" `parent/tool-examples.md` lists verified working calls for each tool on this environment."
                     if (work / "parent" / "tool-examples.md").is_file() else "")
    parts = [f"## The parent, `{assignment['parent_task']}`\n\nThe solver passed it with {attempts[0].get('agent_tool_calls', '?')} "
             f"tool calls; {summary_hint}{world_hint}{examples_hint} Your copy "
             f"(`tasks/{copy}/`) holds these files:\n\n{parent_files(work / 'tasks' / copy)}"]
    if work.is_dir():
        parts.append("## Workspace files\n\n" + workspace_tree(work))
    if assignment.get("track") == "harness" and (tools := tool_list(store, parent.get("environment"))):
        (work / "parent").mkdir(parents=True, exist_ok=True)
        write_text(work / "parent" / "tools.md", "# The tools of the parent's world\n\nAs the host lists them (`?` marks an "
                   f"optional argument).\n\n{tools}\n")
        parts.append("## The tools of its world\n\nWhat the agent can call, with each tool's arguments and description "
                     "in `parent/tools.md` as the host lists them; you need not read the servers' sources to use them. "
                     "Read a server only when you must know how it stores or answers something, and the seed format in "
                     f"`environment/seed.py`.\n\n{tool_names(store, parent.get('environment'))}")
    return parts


def salvage_part(store: Store, assignment: dict, command: str) -> list[str]:
    """What a salvage assignment sees: the frozen task that already passed oracle, its last report
    and transcripts, and the tools of its frozen environment."""
    from trajevo.production.parent import parent_files, tool_list, tool_names, workspace_tree
    work = store.workspace(assignment["direction"]) / assignment["id"]
    task_name = assignment["salvage_task"]
    src_sub = store.submission(assignment["salvage_key"]) or {}
    why = trouble(src_sub)
    digest = assignment.get("environment") or src_sub.get("environment")
    parts = [
        f"## Your job: rescue `{task_name}` (from unfinished `{assignment['salvage_from']}`)\n\n"
        f"An earlier session built `tasks/{task_name}/` and its reference solution already passed `oracle` (and `nop` "
        f"failed), but it ended unfinished. Last rejection summary: **{why or 'not accepted'}**.\n\n"
        "Read `earlier/report.json` and `earlier/solver-summary.md` first (open slices of `earlier/solver-*.md` only "
        "where needed), make **targeted fixes** to `tasks/{0}/` without rewriting from scratch, run "
        f"`{command} check --ablate tasks/{task_name}`, and submit under the same name `tasks/{task_name}`."
        .format(task_name)
        + (" The environment in `environment/` is frozen and read-only: fix the task files only."
           if assignment.get("track") == "harness" else ""),
        "## You work offline\n\nEverything you need is in this workspace. Do not read the reference material or the "
        "run's `references/`, and do not use the network.",
        f"## Current task files (`tasks/{task_name}/`)\n\n{parent_files(work / 'tasks' / task_name)}",
    ]
    if work.is_dir():
        parts.append("## Workspace files\n\n" + workspace_tree(work))
    if assignment.get("track") == "harness" and (tools := tool_list(store, digest)):
        (work / "earlier").mkdir(parents=True, exist_ok=True)
        write_text(work / "earlier" / "tools.md", "# The tools of the frozen environment\n\n" + tools + "\n")
        ex_hint = " Verified call examples are in `earlier/tool-examples.md`." if (work / "earlier" / "tool-examples.md").is_file() else ""
        parts.append(f"## The tools of its world\n\nFull signatures in `earlier/tools.md`.{ex_hint}\n\n{tool_names(store, digest)}")
    return parts


def adopt_part(store: Store, assignment: dict, command: str) -> list[str]:
    from trajevo.production.library import Library, project_of
    item = Library(project_of(store)).item(assignment["seed"])
    world = ("the environment it ran on in `environment/`: yours, and the one it is evaluated on"
             if item["track"] == "harness" else "its Dockerfile on the base image it was built on (rebuilt here when missing)")
    return [
        f"## Your job: hand in `{item['task']}` again, a task an earlier run accepted\n\n"
        f"`{assignment['seed']}` was accepted in run `{item.get('run')}` and the desk chose it as a seed for this "
        f"direction: once accepted here it is a parent that derive assignments build on. It is not counted among the "
        f"run's tasks, so keep it the task it is. Your workspace holds a copy in `tasks/{item['task']}/` and {world}; "
        "`earlier/` has its report and the solver's transcript from that run.\n\n"
        f"Run `{command} check tasks/{item['task']}` and submit it as soon as it passes. This run checks it in full: "
        "against this run's original tasks, its accepted tasks and the judge's review. Change only what the "
        "checks or the reports require; if it cannot pass without becoming another task, "
        f"`{command} done \"<why>\"`.",
        "## You work offline\n\nEverything you need is in this workspace. Do not read the reference material or the "
        "run's `references/`, and do not use the network."]


def coverage(store: Store, direction: str, members: list[tuple[str, dict]] | None = None) -> dict | None:
    """Which of the direction's agent tools its accepted tasks' reference solutions call, and how
    many tasks call each: what the direction trains so far (`members`: its accepted tasks, when the
    caller has them). None off the harness track or before a task is accepted."""
    members = pool(store).get(direction, []) if members is None else members
    environments = [item["environment"] for _, item in members if item.get("track") == "harness" and item.get("environment")]
    listing = store.layout.evaluations / f"environment-{environments[-1][:16]}" / "tools.json" if environments else None
    if listing is None or not listing.is_file():
        return None
    try:
        offered = [tool["name"] for tool in read_json(listing).get("agent", [])]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    used: Counter = Counter()
    for key, _ in members:
        solution = store.layout.tasks / key / "solution.json"
        try:
            steps = read_json(solution).get("steps", []) if solution.is_file() else []
        except (OSError, ValueError):
            steps = []
        used.update({step.get("tool") for step in steps if isinstance(step, dict) and step.get("side", "agent") == "agent"})
    return {"tools": len(offered), "used": {name: used[name] for name in offered if used[name]},
            "unused": [name for name in offered if not used[name]]}


def coverage_line(store: Store, direction: str) -> str | None:
    found = coverage(store, direction)
    if not found:
        return None
    used = sorted(found["used"].items(), key=lambda pair: pair[1])
    line = (f"Of the world's {found['tools']} agent tools, the accepted tasks' reference solutions use "
            f"{len(used)}" + (f" (least used: {', '.join(f'{name} ×{count}' for name, count in used[:6])})" if used else ""))
    if found["unused"]:
        line += f"; none uses {', '.join(found['unused'][:12])}" + (" …" if len(found["unused"]) > 12 else "")
    return line + "."


def library_note(store: Store, direction: dict) -> str:
    """For a build assignment of a direction that started from a library world: where it came from."""
    if not direction.get("world"):
        return ""
    from trajevo.production.library import Library, project_of
    try:
        item = Library(project_of(store)).item(direction["world"])
    except ConfigError:
        return ""
    origin = f"the world of an earlier run (`{item['run']}`)" if item.get("run") else "a world made outside a run"
    return (f" It started as `{direction['world']}`, {origin}, with its summary and notes"
            + ("" if item.get("run") else "; check it against the harness-task skill and run its selftests first") + ".")
