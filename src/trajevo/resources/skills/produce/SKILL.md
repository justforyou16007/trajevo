---
name: produce
description: Build a TrajEvo direction's world (harness environment or Harbor base image) from the reference and make one parent task on it - check it, submit it and improve it from its reports until it is accepted.
---

# A build assignment: the direction's world and one parent task

`assignment.md` says what the desk wants from this direction, the request and its inputs, what
world the direction has so far, which tasks are accepted, what other assignments claimed, why
recent tasks were refused, and how many revisions you may hand in. You are the direction's only builder now; derive
assignments turn every accepted task into more tasks, offline.

## 1. Know what the data is for

Read the brief and as much of the reference the request names as you need: the kind of work the
downstream agent must get good at, how it interacts, how success is judged. Read the direction's
`summary.md` and notes first: earlier builders wrote down what they learned. Look in the run's
`materials/` before collecting anything (collect skill), and add what you collect there with its
source in `materials/sources.md`.

## 2. The world

- **Track**, if the direction has none yet. An agent that only calls business tools, alone or
  talking to a customer: the harness track (harness-task skill), its environment in the direction's
  `environment/`. An agent that needs a shell, files or real software: the Harbor track
  (harbor-task skill), its base image from the direction's `base/` (`trajevo base build`). "In the
  style of X" means X's way of working: its interaction, its tools, how it is judged.
- **Build it for many tasks.** Realistic organisations, people, records and documents, tools a
  range of different tasks can use, rules and exceptions that live in the data. Start with what
  your parent task needs and shape it so more fit; later builders extend it.
- **Keep it working.** Accepted tasks keep the frozen copy they ran on, but derive assignments
  build on the current one: never break a tool or a format earlier tasks use.
- **Reusable pieces** (an MCP server scaffold, a shared service) go to the run's `components/`.

## 3. summary.md

Derive assignments never read the reference. `summary.md` in the direction tells them what it is
like: the interaction, the tool style, how success is judged, the kinds of rules, exceptions and
customers, the language, the length of a typical task. Write it in your own words and keep it
current. Never copy original text into it: the host checks it against the originals and withholds
it when it repeats them.

## 4. The parent task

Claim it first (`trajevo claim "<what it is about>"`; it prints the other claims): a part of the
direction's work no accepted task or claim covers. Make it in `tasks/<name>/`; it is checked against
the original tasks in full and must be your own work, not a copy, translation, paraphrase or
variant of one. `trajevo check tasks/<name>` tries it without the solver: the reference must pass
and doing nothing must fail. Then `trajevo submit tasks/<name>`, in the background: it takes
minutes, goes on if your command is cut off, and submitting the same task again waits for it.

The report has: a copy check against the original tasks, a check against the run's accepted tasks,
the judge's review (blocking criteria reject the task; feedback criteria are advice), the reference,
doing nothing, and the solver's attempt with its transcript. The task is accepted when the reference
passes, doing nothing fails and the solver passes with a clean recording. "Unscored" means a
service failed: submit the same task again and it continues.

## 5. Improve from the report

- The solver failed: was it the task (an unclear request, a check that demands one wording, a rule
  the data does not hold) or the solver? Fix the task when it is the task.
- Blocking review findings: fix exactly what they name.
- Accepted: the host ends this session.

Before you end, `trajevo note "<text>"` what the next assignments should know about the world. If
you cannot go on, `trajevo blocked "<question>"` and end your turn; `trajevo done "<why>"` gives the
assignment up.

## Rules of the run

- Never read or print credentials or configuration files (`configs/`). Never change other runs,
  other assignments' workspaces, `tasks/`, `evaluations/`, `submissions/` or `ledger.jsonl`.
- Use Docker only through `trajevo`: do not stop, remove or prune containers or images.
