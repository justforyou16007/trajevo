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
`shared/materials/` before collecting anything (collect skill), and add what you collect there with
its source in `shared/materials/sources.md`.

## 2. The world

- **Track**, if the direction has none yet, by what the data should teach. Calling one domain's
  business tools well, alone or talking to a customer: the harness track (harness-task skill), its
  environment in the direction's `environment/`. Its agent has only those tools, no shell or files,
  and its context is never compacted, so this track is for tool use, not long work. Work that needs
  a shell, files, real software or a long horizon: the Harbor track (harbor-task skill), its base
  image from the direction's `base/` (`trajevo base build`). "In the style of X" means X's way of
  working: its interaction, its tools, how it is judged.
- **Build it for many tasks.** Realistic organisations, people, records and documents, tools a
  range of different tasks can use, rules and exceptions that live in the data. Start with what
  your parent task needs and shape it so more fit; later builders extend it. On the harness track
  the tools are what the data teaches: a catalogue like a real system's, with neighbours easy to
  confuse, arguments and errors as a real API has them (the harness-task skill says more).
  `assignment.md` shows which tools the accepted tasks use and which none does yet.
- **A world from the library.** When the direction started from an earlier run's world,
  `assignment.md` says so: read its summary and notes and run its selftests first; a world made
  outside a run (`assignment.md` says so) may need fixing against the harness-task skill.
- **Keep verifiers concise and worlds reusable**: use `initial`, `unchanged`, and `unchanged_except`
  from `trajevo_verify` instead of hand-computing SHA-256 digests in `verify.py`; place shared
  domain verifier helpers in `environment/provided/`. Once the direction's world already supports
  your new parent task, avoid unnecessary edits to `environment/` so derived tasks share the same
  frozen environment digest and cached tool metadata/examples.
- **Keep it working.** Accepted tasks keep the frozen copy they ran on, but derive assignments
  build on the current one: never break a tool or a format earlier tasks use.
- **Reusable pieces** (an MCP server scaffold, a shared service) go to the run's `shared/components/`.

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
and doing nothing must fail; on the harness track, run `trajevo check --ablate tasks/<name>` once
right before your first `trajevo submit` to catch any unrequired reference write step before review.
Then `trajevo submit tasks/<name>`, in the background: it takes minutes, goes on if your command is
cut off, and submitting the same task again waits for it.

The report has: a copy check against the original tasks, a check against the accepted tasks of this run and earlier ones,
the judge's review (blocking criteria reject the task; feedback criteria are advice), the reference,
doing nothing, and the run's model's tries with their transcripts. The task is accepted when the
reference passes, doing nothing fails and a try passes with a clean recording. "Unscored" means a
service failed: submit the same task again and it continues.

## 5. Improve from the report

The report shows how many of its tries the model passed. When the run asks for it, a task the model
passes too often (or too rarely) does not count: change it where the transcripts show the work came
easy (or where it went wrong), and submit it again under the same name.

- Every try failed: was it the task (an unclear request, a check that demands one wording, a rule
  the data does not hold) or the model? Fix the task when it is the task.
- Blocking review findings: fix exactly what they name.
- Accepted and counted: the host ends this session.

Before you end, `trajevo note "<text>"` what the next assignments should know about the world. If
you cannot go on, `trajevo blocked "<question>"` and end your turn; `trajevo done "<why>"` gives the
assignment up.

## Rules of the run

- Never read or print credentials or configuration files (`configs/`). Never change other runs,
  other assignments' workspaces, or anything in the run's `evidence/` (frozen tasks, verdicts, the ledger).
- Use Docker only through `trajevo`: do not stop, remove or prune containers or images.
