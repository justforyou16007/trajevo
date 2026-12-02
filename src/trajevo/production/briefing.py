"""Assignment page (`assignment.md`) rendering, shared direction summaries, rejection summaries, and
tool coverage helpers. Separated from `production/assignments.py` so scheduling policy and document
presentation stay focused and independently readable."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from trajevo.core.config import Config, ConfigError
from trajevo.core.fsutil import read_json, write_text
from trajevo.core.state import Store
from trajevo.production import assignments as planner

SHOWN_TASKS = 30  # accepted tasks listed on an assignment's page; `status` lists every one
CLAIM_CHARS = 300  # of each claim on the page; claims.md holds them whole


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


def render(store: Store, config: Config, assignment: dict, command: str) -> str:
    """assignment.md: what this session is to make, what exists already and how to reach the host."""
    direction = store.direction(assignment["direction"])
    work = {item["id"]: item for item in store.assignments().values()}
    members = planner.pool(store).get(direction["id"], [])
    own = planner.made(store, members)
    parents = [key for key, _ in own if planner.lineage(store, key, work)[1] == 0]
    seeds = len(members) - len(own)
    shared = store.workspace(direction["id"])
    settings = config.assignments
    limit = planner.revision_limit(assignment, config)
    backstop = assignment.get("minutes", settings.backstop_minutes)
    parts = [f"# Assignment `{assignment['id']}` — direction `{direction['id']}`: {direction['title']}",
             f"Kind: **{assignment['kind']}**. One task. You may hand in **{limit} revisions** for "
             "evaluation (a revision a service failure left unscored does not count): submit a first version as soon "
             "as it passes `check`, and improve it from the reports. Messages from the host and the desk reach you "
             f"while you work. A session still at work after {backstop:.0f} minutes is stopped.",
             f"## What the desk wants\n\n{direction['brief']}\n\nThis direction's share is {direction['count']} of the run's "
             f"{store.target()} accepted tasks; build assignments make at least {planner.parents_wanted(direction)} parent tasks for "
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
    images = planner.bases(store, direction["id"])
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
    copy = planner.copy_name(assignment)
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
    members = planner.pool(store).get(direction, []) if members is None else members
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
