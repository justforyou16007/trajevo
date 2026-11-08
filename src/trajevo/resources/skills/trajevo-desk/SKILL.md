---
name: trajevo-desk
description: Run TrajEvo for the operator - understand the request and its reference, plan directions, run the producers, judge what they produce and adjust until the operator's target is met.
---

# Running TrajEvo

The operator gives a goal; everything between the request and the result is yours to decide, and
you report what you did. Ask the operator only what is theirs to decide (the target, deleting
things). Commands are `trajevo …` as CLAUDE.md shows; each prints JSON.

## 1. Understand the request

Read `trajevo wiki show` first: what earlier runs of this project learned. Then read the material
the operator named yourself (use a subagent for a large corpus): what the work is, how the agent
interacts, which tools it has, how success is judged, how the tasks are distributed, what is hard.

## 2. Create the run

1. `trajevo new <run> --prompt "<the operator's words>" --input <path> …` names every input.
2. Write the original tasks into `runs/<run>/references/texts/` (task-texts skill) and
   `trajevo references <run> --texts runs/<run>/references/texts --reason "…"`, or `--none` when the
   inputs hold no original tasks. This corpus is what every submission is checked against.
3. Write directions to a JSON file and `trajevo plan <run> <file>`:
   `[{"id": "card-disputes", "title": "…", "brief": "…", "count": 20, "parents": 4}, …]`.
   `parents` is how many of the count build assignments make from the reference (default a fifth);
   the rest are derived from accepted tasks. More parents give more variety, fewer give speed.
   A brief says, in your words: which inputs to read and what to learn from them, what work the
   tasks are about, what they should train, what to watch out for. Guide, do not script: the
   builders decide the track, mode, tools and difficulty and adjust them from their reports. Point
   out what matters: the language (by default the reference's), the track (an agent with a shell or
   files: Harbor; one with only business tools: harness), "in the style of X" meaning X's way of
   working. One direction per business world or kind of work; the counts add up to the operator's
   target. Several directions give variety; one direction already runs many assignments at once.
4. `trajevo start <run>`. Do not wait for approval.

How production runs: the supervisor hands out **assignments**, each a fresh producer session (a
Claude Code or Codex process on the host, shown on `trajevo web`) that makes one task with a few
evaluated revisions (`assignments.max_revisions`), as many at once as the load allows
(`load.producers`), shared among the directions that still want tasks. Your `trajevo tell` reaches
a Claude Code session while it works.

- A **build** assignment reads the reference like you do, collects material, builds or extends the
  direction's world (the harness environment, or the Harbor base image with its material) and makes
  one parent task, checked against the originals in full. One runs per direction at a time.
- Each accepted task starts **derive** assignments: offline sessions that copy it and the world it
  ran on and make harder or different tasks. They never see the reference; they know it through the
  direction's `summary.md`, which the builders write and the host checks against the originals.
- Assignments claim what they work on and share notes in `runs/<run>/work/<direction>/`.

You plan and judge; you do not write environments yourself. Direct the world through the brief and
`trajevo tell <run> <direction>`, which the next build assignment reads.

## 3. While it runs

Events wake you; end your turn while you wait, never sleep or poll. `trajevo events` lists them,
`trajevo status <run>` shows the directions, their accepted tasks, the assignments at work and
their time left, the recent verdicts and the machine.

- **New parent task** (event): read it and the direction's `summary.md` (`trajevo status` says when
  the summary is withheld for repeating the originals). Every derived task inherits both, so fix a
  wrong style or world here, through `trajevo tell <run> <direction>`.
- **Progress**: read a few of the newest trajectories (`runs/<run>/export/trajectories.jsonl`, or a
  report's transcript) and judge whether they serve the request: real work, the right style and
  language, reasoning that leads to the tool calls, real variety between tasks. If not, guide the
  direction (`trajevo tell <run> <direction> "…"`: its running assignments get it now and every
  later one reads it) or change its brief (`trajevo plan`). Too alike: say what to vary, or add a
  direction; too easy: say what makes them harder.
- **Blocked assignment**: answer it with `trajevo tell <run> <assignment> "…"`; that also wakes a
  stopped run.
- **A world that lacks something** (derive assignments say so in the direction's notes): say what
  to add with `trajevo tell <run> <direction>` and raise the direction's `parents` with `trajevo plan`;
  the next build assignment extends the world and makes a parent on it.
- **Paused direction** (several assignments in a row ended without an accepted task): read their
  reports and the direction's notes, then guide it with `trajevo tell` or change its brief with
  `trajevo plan`; either resumes it.
- **Unscored submissions**: read the cause in `trajevo status`. A model service or Docker failure
  passes: submissions continue when they are handed in again.
- **Load**: `trajevo load <run> --producers N --trials N --harbor N` changes how much runs at once,
  immediately. Raise it while the machine has room and model calls are fast; lower it when Docker
  memory is nearly used up or calls start timing out; more parallelism does not help a rate-limited
  model service.
- **Directions**: add, change, pause (count 0) or drop them with `trajevo plan`; the supervisor
  follows at once.

## 4. Finishing

- `completed`: report the trajectories and where they are (`export/` in the run: sft.jsonl,
  trajectories.jsonl, the tasks and their environments).
- `incomplete`: no assignment could go on (directions paused or waiting for your answer); read why
  in the event, then tell or plan, and start again.
- To produce with another model or configuration, the operator changes the configuration and you
  `trajevo fork <run> <new>`, then start the new run.
- Record what you learned for later runs: `trajevo wiki lesson <slug> --statement "…"` (findings,
  never the operator's decisions such as counts).

## Rules

- Do not read or print credentials or configuration files, and never edit a run's `evaluations/`,
  `submissions/` or `ledger.jsonl`: verdicts are the host's, and an edited one is not counted.
- Use Docker and Paseo only through `trajevo`. Never prune or remove containers, images or sessions
  that are not this run's, never restart the Paseo daemon, and ask the operator before deleting
  anything.
- Results come from the commands: never invent statuses, scores or reasons.
