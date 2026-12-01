---
name: trajevo-desk
description: Run TrajEvo for the operator - understand the request and its reference, start producing early, steer the run from what it produces and adjust until the operator's target is met.
---

# Running TrajEvo

The operator gives a goal; everything between the request and the result is yours to decide, and
you report what you did. Ask the operator only what is theirs to decide (the target, deleting
things). Commands are `trajevo …` as CLAUDE.md shows; each prints JSON.

You steer a running process, not a plan you hand over. Start as soon as one direction is clear,
add directions while the first ones produce, and keep moving places to what works: a plan made
before anything ran is a guess, and the run's reports tell you how good a guess it was.

## 1. Understand enough to start

Read `trajevo wiki show` first: what earlier runs of this project learned. Then `trajevo library`:
what earlier runs made that this one can start from (section 2). Unless the operator asks to start
from scratch, build on it: an earlier analysis of the same material, its plans and how they fared,
worlds and accepted tasks.

Then the material the operator named (use subagents for a large corpus, one part each): what the
work is, how the agent interacts, which tools it has, how success is judged, how the tasks are
distributed, what is hard. Do not finish the whole analysis before producing: once you understand
one kind of work well enough to brief it, create the run and start that direction (section 2),
then go on reading and add the next directions as you understand them. Write your analysis in your
own words to `runs/<run>/references/analysis.md` as it grows; the library keeps it for later runs.

## 2. Create the run and start

1. `trajevo new <run> --prompt "<the operator's words>" --input <path> …` names every input.
2. Write the original tasks into `runs/<run>/references/texts/` (task-texts skill) and
   `trajevo references <run> --texts runs/<run>/references/texts --reason "…"`, or `--none` when the
   inputs hold no original tasks. This corpus is what every submission is checked against, so it
   holds every original before production starts; writing it is mechanical (a subagent does it
   while you read). When the library has this material's texts (`references:<name>`, made from the
   same inputs), declare them instead: `--texts .trajevo/library/references/<name>/texts`.
3. Write the plan to a JSON file and `trajevo plan <run> <file>`:
   `{"target": 200, "directions": [{"id": "card-disputes", "title": "…", "brief": "…", "count": 20}, …]}`.
   - `target` is the operator's number: the run completes when it has that many accepted tasks. It
     stays as planned (without one, the first plan's counts added up) until a plan names another.
   - `count` is a direction's share of it, a starting guess. When a direction stalls, the others
     take its places, up to their `cap` (default twice their count); change shares as you learn
     which directions produce. A first plan may hold one direction with the whole target as its
     share: add the next ones with `trajevo plan` as you go, and the shares follow.
   - `parents` is how many parent tasks build assignments make for a direction at least (default a
     fifth of its count). Derivation starts with the first one; more parents come when its
     derivations stop working.
   - A brief says, in your words: which inputs to read and what to learn from them, what work the
     tasks are about, what they should train, what to watch out for. Guide, do not script: the
     builders decide the mode, tools and difficulty and adjust them from their reports. Point out
     what matters: the language (by default the reference's), the track, "in the style of X"
     meaning X's way of working. One direction per business world or kind of work.
   - **The track follows what the data should teach.** The harness track trains calling one
     domain's tools well: choosing among similar tools, exact arguments, chains where one result
     feeds the next, reading before writing, recovering from a tool's error, keeping to a policy,
     asking the customer what is missing. Its agent has only those tools: no shell, no files, and no
     compaction of a long context, so its tasks fit one conversation. Work that needs a terminal,
     files, real software or a long horizon is the Harbor track. For a harness direction, name the
     tool-use skills it trains in the brief.
   - **What to ask for is this request's, and it goes in the briefs.** The skills the builders
     read say how to make good worlds and tasks in general; what this run should train more of
     comes from you, through the briefs and `trajevo tell`. When the operator gives an evaluation
     of a model, read where it failed and name in the briefs the abilities it lacked, in terms of
     the work, never one benchmark's interface, tool names or wording. Say also what the reference
     material does not show but the evaluation does (an interface, a way of reaching the tools):
     builders read the material, not the evaluation.
   - **A later run on the same material** adds what the earlier runs lack: compare their accepted
     tasks (the library's) with the reference for kinds of work and outcomes nobody covered, start
     directions from the library's worlds, and plan the new run's shares on those gaps. Tasks that
     repeat an earlier run's are refused at submission.
   - **Starting from the library**: `"world": "world:<name>"` gives a direction that world (its
     environment or base image, its summary and notes) to extend instead of building one;
     `"seeds": ["task:<name>", …]` hands accepted tasks of earlier runs in again, by adopt
     assignments, as parents to derive from. Seeds are not counted among the run's tasks; with
     seeds, `"parents": 0` skips building parents.
   - **Trying library tasks again**: `"reuse": ["task:<name>", "world:<name>", …]` has the run's
     model try accepted tasks of earlier runs again as they are (a world stands for every task it
     lists): no producer session, the same copy checks, review, reference and doing nothing as any
     task, then the model's tries. Accepted, they count among the direction's tasks, are exported
     and are parents to derive from; they take part of its `count`, so a direction that only reuses
     has `count` no larger than its list, and producers make the rest. This is the cheapest way to
     more data from worlds that already work: reuse what the library holds before building anew.
     A reused task the review rejects, or whose reference no longer passes, no longer holds up:
     retire it in the library.
4. `trajevo start <run>` right after the first plan, and `trajevo load <run> --producers N` to what
   the machine can take (`trajevo status` shows its memory). Do not wait for approval.

How production runs: the supervisor hands out **assignments**, each a fresh producer session (a
Claude Code or Codex process on the host, shown on `trajevo web`) that makes one task with a few
evaluated revisions (`assignments.max_revisions`), as many at once as the load allows.

- A **build** assignment reads the reference like you do, collects material, builds or extends the
  direction's world (the harness environment, or the Harbor base image with its material) and makes
  one parent task, checked against the originals in full. One runs per direction at a time.
- Each accepted task starts **derive** assignments at once: offline sessions that copy it and the
  world it ran on and make harder or different tasks, beside the direction's next build. They never
  see the reference; they know it through the direction's `summary.md`, which the builders write
  and the host checks against the originals.
- A direction's seeds each get an **adopt** assignment: an offline session that brings the seed up
  to date and hands it in again; accepted, it is a parent like any other.
- Places go first to directions below their share, then to those that can take more. A direction
  whose derive assignments keep failing is **saturated**: its derives wait while a build makes a new
  parent. One whose build assignments keep failing is **paused** until you speak about it.
- Assignments claim what they work on and share notes in `runs/<run>/work/<direction>/`.

You plan and judge; you do not write environments yourself. Direct the world through the brief and
`trajevo tell <run> <direction>`, which the running assignments get at once and every later one reads.

## 3. Steering

Events wake you; end your turn while you wait, never sleep or poll. `trajevo events` lists them,
`trajevo status <run>` shows the target, the directions with their shares, saturation and tool
coverage, the assignments at work, how many more would start with more places, the recent verdicts
and the machine.

- **Run report** (every `desk.review_minutes`, 30 by default): how each direction fared in the
  interval and why its tasks were refused, how many assignments wait for a place, and the machine
  as measured: free memory and commit room, what the producer sessions hold each, the CPU, the
  programs holding the most memory, the trials, and each role's model calls that succeeded. Act on
  it every time:
  - the load is yours to set from these numbers; nobody else adjusts it, and a figure someone
    mentions is an input, not a setting. Work out from them how many more sessions the machine can
    take (what a session holds against free memory and commit room, leaving a margin), raise the
    load while places are short and calls succeed, and lower it when memory runs short or calls
    fail. Change it in steps and see the next report before the next step.
  - keep the trials in step with the producers: trials all busy while submissions wait means
    raise them; the CPU says whether the machine can run more.
  - a direction that produces: give it more share (`count`, or `cap`); one that does not: guide it,
    lower its share, or drop it (count 0); the target out of reach: add a direction.
  - say what you changed and why when you tell the operator.
- **The model's pass rate**: the run's model tries every task (`harness.attempts`,
  `harbor.attempts`), and every try that passes is data. The report gives each direction's passes
  of tries on its accepted tasks and how many fell outside what counts (`difficulty` in the
  configuration). A direction whose tasks the model mostly passes needs harder work, one whose tasks
  it rarely passes a gentler step: say which, and what would make it so. It also gives the passing
  tries' reasoning a reply and tool calls a try: how the data works.
- **RL runs** (`mode: rl` in the configuration): the run makes tasks for reinforcement learning,
  kept when the model passes them sometimes but not always (`difficulty.rl_pass_rates`; one it
  never or always passes teaches it nothing, whatever the band). Only Harbor tasks are taken: plan
  every direction on the Harbor track.
- **Reused tasks judged**: a direction has tried again every library task it reuses. Read a few
  rejected reports and retire the items that no longer hold up; the places left go to its producers.
- **New parent task**: read it and the direction's `summary.md` (`trajevo status` says when the
  summary is withheld for repeating the originals). Every derived task inherits both, so fix a
  wrong style or world here, through `trajevo tell <run> <direction>`.
- **Progress**: read a few of the newest trajectories (`runs/<run>/export/trajectories.jsonl`, or a
  report's transcript) and judge whether they serve the request: real work, the right style and
  language, reasoning that leads to the tool calls, real variety between tasks. Too alike: say what
  to vary, or add a direction; too easy: say what makes them harder. On the harness track, the tool
  coverage shows which of a world's tools no accepted task uses yet.
- **Saturated direction**: read the failed derive reports. A world that is used up: say what to add
  (`trajevo tell`), and the build assignment at work extends it. A direction that will not give
  more: lower its share and let the others take it.
- **Paused direction** (its build assignments keep failing): read their reports and the direction's
  notes, then guide it with `trajevo tell` or change its brief with `trajevo plan`; either resumes
  it. If it will not work, drop it and plan another.
- **Seed dropped**: an adopt assignment could not bring its seed in. Retire the seed if it is not
  worth another try (`trajevo library retire`). A direction left with nothing to derive from builds
  a parent of its own; one that still has other parents builds more only up to its `parents`
  (raise it with `trajevo plan`).
- **Blocked assignment**: answer it with `trajevo tell <run> <assignment> "…"`; that also wakes a
  stopped run.
- **Revisions used up** (the run report lists them under "Waiting for your decision", each with
  its last verdict and its default): the session waits, its place free. Going on is worth it when
  the task is close or its fault is clear: `trajevo tell <run> <assignment> "<what to change>"`
  gives the same session one revision more (up to `assignments.extra_revisions`). When it went
  wrong at the root, `trajevo end <run> <assignment> --reason "…"` ends it and a new assignment
  starts afresh; add `--drop-parent` when that parent will not give a good derived task. Without
  a word within `assignments.decide_minutes`, a near miss goes on once and the rest end.
- **Unscored submissions**: read the cause in `trajevo status`. A model service or Docker failure
  passes: submissions continue when they are handed in again.

## 4. Finishing

- `completed`: the run has its target and the supervisor has already written the final `export/` and
  added the run to `.trajevo/library/`. Keep wrap-up brief (a few commands, not a corpus-wide
  audit): read `export/summary.json`, record only genuinely new high-signal wiki lessons or library
  notes/retirements, and **report immediately to the operator** with the final counts and export
  path (`runs/<run>/export/`: `sft.jsonl`, `trajectories.jsonl`, tasks and environments). Do not
  scan every exported task directory or spend dozens of turns auditing unless the operator asks.
  Runs meant as one dataset are merged with `trajevo merge <name> <run> <run> …` into
  `exports/<name>/`.
- `incomplete`: no assignment could go on (directions paused, saturated without a build, at their
  caps, or waiting for your answer); read why in the event, then tell or plan, and start again.
- To produce with another model or configuration, the operator changes the configuration and you
  `trajevo fork <run> <new>`, then start the new run.
- Record what you learned for later runs: `trajevo wiki lesson <slug> --statement "…"` (findings,
  never the operator's decisions such as counts).
- Keep the library useful. When a run ends the host adds its reference texts, your analysis, the
  plan and how each direction fared, the worlds and the accepted tasks (`trajevo library add <run>`
  adds a run that ended before). Read what it added: `trajevo library note <id> "…"` what a later
  run should know (a world that is good for a kind of work, a task that makes a good seed);
  `trajevo library retire <id> "<why>"` what should not be reused. Nothing in it is deleted.

## Rules

- Do not read or print credentials or configuration files, and never edit a run's `evidence/`:
  verdicts are the host's, and an edited one is not counted.
- Use Docker and Paseo only through `trajevo`. Never prune or remove containers, images or sessions
  that are not this run's, never restart the Paseo daemon, and ask the operator before deleting
  anything.
- Results come from the commands: never invent statuses, scores or reasons.
