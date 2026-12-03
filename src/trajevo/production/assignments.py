"""Assignments: the unit the supervisor hands out. Each assignment produces one task with a revision
budget and a hard backstop deadline; most start a fresh producer session, while warm Claude Code
harness derive sessions may reuse one live host session across up to `assignments.tasks_per_session`
tasks on the same frozen environment.

- A **build** assignment works where the desk works: it reads the reference, collects material,
  builds or extends its direction's world (the harness environment in `work/<direction>/environment/`,
  or the Harbor base image in `work/<direction>/base/`) and makes one *parent* task, which passes the
  full check against the originals. One build assignment per direction runs at a time, so the
  direction's world has one writer: while the direction has fewer parents than it wants (`parents`,
  outside the final 5% tail window), while it has nothing to derive from, or whenever its derivations
  stop working.
- A **derive** assignment works offline on a copy of an accepted task (its parent) and the world it
  ran on, which it may not change, and turns it into a new, harder or different task. It never sees
  the reference; what it knows of it is the builders' `summary.md`, checked against the originals.
  Derivation starts with the first accepted task and runs beside the direction's build.
- A **salvage** assignment works offline in a short, fresh-context session on an earlier unfinished
  `build` or `derive` revision that already passed `oracle` (and failed `nop` with clean copy checks),
  applying targeted fixes under the original task name.
- An **adopt** assignment works offline on a copy of a seed, a task an earlier run accepted, from
  the project's library (`seeds` in directions.json), with the environment it ran on: it brings
  both up to date where TrajEvo changed and hands the task in again. Accepted, the seed is a parent
  to derive from, but it is not counted among the run's tasks nor exported: it is not new work.

Places follow what works. The run wants its target; a direction's `count` is its share. A direction
whose derivations keep failing is *saturated*: its derives wait for a new parent. One whose builds
keep failing is *paused* for the desk. What they leave goes to the directions that produce, up to
their `cap`.

Every accepted task joins its direction's pool. The parent of a derive assignment balances family
usage, tree breadth and depth (`depth + effective_uses`), going at most `assignments.max_depth` deep
and at most `assignments.max_family_descendants` total descendants per root parent family."""
from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
import time

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import copy_tree, read_json, write_text
from trajevo.core.state import ASSIGNMENT_ENDED as ENDED, ASSIGNMENT_LIVE as LIVE, Store  # noqa: F401 (re-exported)
from trajevo.production import ledger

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


def run_capacity(store: Store, members: dict[str, list[tuple[str, dict]]], existing: dict[str, dict],
                 exclude: str | None = None) -> tuple[list[dict], list[dict], dict[str, list[dict]], dict[str, int], int, int]:
    """Single-pass capacity snapshot shared by `plan_next` and live-session reuse:
    `(directions, live_all, live_by_dir, waiting, target, left)`."""
    from trajevo.production.reuse import pending
    directions = store.directions()
    live_all = [item for k, item in existing.items() if k != exclude and item["status"] in LIVE and item["kind"] != "adopt"]
    live_by_dir: dict[str, list[dict]] = {}
    for item in live_all:
        live_by_dir.setdefault(item["direction"], []).append(item)
    waiting = {direction["id"]: pending(store, direction["id"]) for direction in directions}
    target = store.target()
    left = target - sum(len(made(store, items)) for items in members.values()) - len(live_all) - sum(waiting.values())
    return directions, live_all, live_by_dir, waiting, target, left


def derivable_parents(store: Store, config: Config, mine: list[tuple[str, dict]], existing: dict[str, dict],
                      subs: dict[str, dict], *, env_digest: str | None = None
                      ) -> tuple[list[tuple[str, dict]], dict[str, tuple[str, int]], Counter]:
    """Eligible parent tasks in `mine` honoring `max_depth`, `dropped_parents`, `max_family_descendants`,
    and optional `env_digest` prefix match. Returns `(derivable, lineages, fam_counts)`."""
    lineages = {key: lineage(store, key, existing, subs) for key, _ in mine}
    fam_limit = config.assignments.max_family_descendants
    fam_counts = family_descendants(store, mine, existing, subs)
    dropped = set(store.data.get("dropped_parents", []))  # the desk ended derivation from them
    prefix = env_digest[:16] if env_digest else None
    derivable = [
        (key, item) for key, item in mine
        if lineages[key][1] < config.assignments.max_depth
        and key not in dropped
        and (fam_limit is None or fam_counts[lineages[key][0]] < fam_limit)
        and (prefix is None or (item.get("environment") or "")[:16] == prefix)
    ]
    return derivable, lineages, fam_counts


def _direction_state(store: Store, config: Config, direction: dict, mine: list[tuple[str, dict]],
                     dir_asgns: list[dict], live: list[dict], waiting: int, left: int, tail_window: int,
                     existing: dict[str, dict], subs: dict[str, dict]) -> dict | None:
    """Prepare one direction's scheduling state for `plan_next`, or None if closed/paused."""
    name = direction["id"]
    if direction["count"] == 0 or paused(store, config, name):
        return None
    if direction.get("source") == "import":
        # Its tasks come from a benchmark (`trajevo import`), so there is nothing to write.
        # The next version gives such a direction producers of its own: build assignments to
        # make parent operators and derive assignments to vary them.
        return None
    own = made(store, mine)
    room = cap(direction, config) - len(own) - len(live) - waiting
    seeds = seeds_waiting(store, direction)
    if room <= 0 and not seeds:
        return None
    stalled = saturated(store, config, name, mine, subs)
    derivable, lineages, fam_counts = derivable_parents(store, config, mine, existing, subs)
    if stalled:
        derivable = []
    parents = sum(lineages[key][1] == 0 for key, _ in own)
    adopting = bool(seeds) or any(item["kind"] == "adopt" and item["status"] in LIVE for item in dir_asgns)
    salvage = salvageable(store, name, existing, subs) if config.assignments.salvage_enabled else []
    building = any(item["kind"] == "build" for item in live)
    mine_all = sorted((item for item in dir_asgns if item["kind"] in ("build", "derive")),
                      key=lambda item: item.get("created_at", 0))
    # Outside the final 5% tail (and while the direction still has room for descendants),
    # keep building up to `parents_wanted`; in the tail, prefer fast derives/salvages unless
    # the direction is saturated or has nothing to derive from.
    want_parents = parents < parents_wanted(direction) and left > tail_window and room > 1
    return {"room": room, "share": direction["count"], "served": len(own) + len(live) + waiting, "seeds": seeds,
            "busy": len(live), "derivable": derivable, "salvage": salvage,
            "lineages": lineages, "fam_counts": fam_counts,
            "last": mine_all[-1]["kind"] if mine_all else None,
            "handed": len(dir_asgns),
            "build": not building and (want_parents or bool(stalled) or (not derivable and not adopting))}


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
    now = time.time() if now is None else now
    existing = store.assignments()
    free = store.load(config)["producers"] - working(store) if free is None else free
    if free <= 0:
        return []
    members = pool(store) if members is None else members
    subs = store.submissions()
    directions, live_all, live_by_dir, waiting, target, left = run_capacity(store, members, existing)
    tail_window = max(1, round(target * 0.05)) if target > 0 else 0
    by_dir: dict[str, list[dict]] = {}
    for item in existing.values():
        by_dir.setdefault(item["direction"], []).append(item)
    open_ = {}
    for direction in directions:
        name = direction["id"]
        state = _direction_state(store, config, direction, members.get(name, []), by_dir.get(name, []),
                                 live_by_dir.get(name, []), waiting[name], left, tail_window, existing, subs)
        if state is not None:
            open_[name] = state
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


def _prepare_frozen_workspace(store: Store, work: Path, src_key: str, task_name: str, track: str | None,
                              env_digest: str | None, notes_dir: str, evidence_files: tuple[str, ...]) -> None:
    """Populate a derive or salvage workspace from a frozen task revision, its frozen harness
    environment, selected evaluation evidence files, and generated compact context summaries."""
    target = work / "tasks" / task_name
    if not target.exists():
        copy_tree(store.layout.tasks / src_key, target)
    src_sub = store.submission(src_key) or {}
    digest = env_digest or src_sub.get("environment")
    if track == "harness" and digest and not (work / "environment").exists():
        copy_tree(store.layout.environments / digest[:16], work / "environment")
    evidence = store.layout.evaluations / src_key
    notes = work / notes_dir
    notes.mkdir(exist_ok=True)
    for name in evidence_files:
        if (evidence / name).is_file() and not (notes / name).exists():
            (notes / name).write_bytes((evidence / name).read_bytes())
    from trajevo.production.parent import solver_summary, tool_examples, world_index
    if not (notes / "solver-summary.md").exists():
        if summary_md := solver_summary(evidence, src_sub):
            write_text(notes / "solver-summary.md", summary_md)
    if track == "harness" and (work / "environment").is_dir():
        if not (notes / "world-index.md").exists() and (idx_md := world_index(work / "environment")):
            write_text(notes / "world-index.md", idx_md)
        if not (notes / "tool-examples.md").exists() and (ex_md := tool_examples(store, digest)):
            write_text(notes / "tool-examples.md", ex_md)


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
    elif assignment["kind"] == "salvage":
        _prepare_frozen_workspace(
            store, work, assignment["salvage_key"], assignment["salvage_task"], assignment.get("track"),
            assignment.get("environment"), "earlier", ("report.json", "solver-001.md", "solver-002.md", "solver-003.md"),
        )
    elif assignment["kind"] == "derive":
        _prepare_frozen_workspace(
            store, work, assignment["parent"], copy_name(assignment), assignment.get("track"),
            None, "parent", ("report.json", "solver-001.md"),
        )
    return work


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


# Assignment page rendering and direction text/coverage helpers live in `production/briefing.py`;
# re-exported here so existing callers and tests keep working unchanged.
from trajevo.production.briefing import (  # noqa: E402, F401
    CLAIM_CHARS,
    SHOWN_TASKS,
    adopt_part,
    build_part,
    claims,
    coverage,
    coverage_line,
    derive_part,
    first_line,
    library_note,
    parent_part,
    render,
    salvage_part,
    shared_summary,
    shared_text,
    summary,
    trouble,
)
