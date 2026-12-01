---
name: derive
description: Derive a new TrajEvo training task, offline, from a copy of an accepted task and the world it ran on - harder or aimed at another weakness - check it, submit it and improve it from its reports until it is accepted.
---

# A derive assignment: a new task from an accepted one

Your workspace holds a copy of an accepted task (the parent) in `tasks/<name>/`, the world it ran on
(harness: a copy of its environment in `environment/`; Harbor: its Dockerfile on the direction's
base image), and in `parent/` its report, the solver's transcript and (harness) the tools of its
world with their arguments. `assignment.md` has the desk's brief, the direction's accepted tasks
and claims, recent rejections and how many revisions you may hand in; `reference.md` says what the
reference is like (from the builders).

You work offline: everything you need is here. Do not read the reference material or the run's
`references/`, and do not use the network.

## Work in few steps

Every step is a model call, and long contexts slow down every subsequent call. Keep your context
small and finish in one clean pass:

- Read `assignment.md` and `reference.md` once and work from them. `assignment.md` already lists the
  workspace files and the parent's small files, so do not run exploratory `ls` / `Get-ChildItem`
  loops or re-read files shown on the page.
- Read `parent/solver-summary.md` first instead of ingesting the entire `parent/solver-001.md`; only
  open slices (`offset`/`limit`) of `parent/solver-001.md` when you need a specific tool output.
- Read `parent/world-index.md` to see the environment's base tables and sample IDs,
  `parent/tools.md` for tool arguments, and `parent/tool-examples.md` (when present) for verified
  call examples—do not run dozens of `Get-Content` / `Select-String` calls over `environment/base/`
  or server sources unless you need one exact behavior.
- Use `trajevo claim --check "<idea>"` to check for overlap instead of reading the entire `claims.md`.
- Write a changed file whole with one `Write` rather than many small edits; write new seed files
  whole too. Keep `verify.py` concise by using `unchanged` / `unchanged_except` from `trajevo_verify`
  instead of hand-computing SHA-256 hashes. Do not read a file again that you have just written.
- Build the new `seed/` and executable `solution.json` first, verify with `trajevo check --replay-only`
  if needed, then align `instruction.md`/`persona.md` and `verify.py`, pass `trajevo check`, and
  submit early; let the report tell you what to improve rather than polishing before anything is judged.

## 1. Read the parent

Its request, data, reference solution and checks (on your page); then the transcript: how the
solver went about it, where it hesitated, what it got wrong before it got it right, what it never
had to do. Its report also says at which reasoning effort its tries ran, how often they passed and
how much they reasoned a reply: start your task's `reasoning_effort` from that.

## 2. Decide what your task teaches

Something the parent does not—either **laterally** at the same clean scope (a different workflow,
an unused tool, a different policy or error-recovery branch) or **harder** where the parent came too
easy. Do not keep piling more records and giant verifiers onto every generation:

- a different workflow or unused tool in the same world at a clean, bounded scope;
- facts spread over a couple of records, documents or apps;
- an exception, distractor, or policy refusal that looks in scope and is not;
- a recoverable tool error or prerequisite check the parent did not exercise;
- a customer who is vague, mistaken or withholds something (conversation tasks);
- or aim at another weakness `parent/solver-summary.md` shows.

On the harness track the task trains tool use, so add a tool-use skill the parent does not ask
for: choosing among similar tools, exact arguments taken from earlier results, a chain where one
result decides the next call, reading before writing, recovering from a tool's error, a policy that
forbids or requires an action, asking the customer for what is missing. Tools no accepted task uses
yet (`assignment.md` lists them) are a good place to go. Say which skill in your claim.

The direction's brief and the desk's guidance on your page say what this run wants more of; go
there first when they name something.

Changing names and numbers is not a new task, and the host refuses a request that mostly repeats an
accepted one. Claim it in one line (`trajevo claim "<how yours differs>"`); it prints the other
claims, so change course if one is too close.

## 3. Change the copy (structural incremental edit, not a full rewrite or surface reskin)

Keep the directory name. Everything in your task's directory is yours to change; the world it runs
on is not.

Prefer **structural incremental edits** over rebuilding the entire `seed/` from scratch: keep the
parent's background records/tables intact where possible, and inject a targeted new scenario, policy
exception, error-recovery branch, or unused-tool workflow on top of them. Do **not** merely swap
names and numbers (that fails duplicate checks and teaches nothing), and do **not** needlessly
rewrite every untouched seed file from zero.

- **Harness**
  - Yours to change: `instruction.md` or `persona.md`, the task's own `system.md` (add one to
    replace the environment's system prompt for this task), `task.json` (mode, the tools it offers,
    call and turn limits, reasoning and its effort, skills), `seed/`, `solution.json` and `tests/verify.py`.
  - Not yours: the environment. Your task runs on the parent's environment as it was frozen: its
    servers and tools, `seed.py`, `export.py`, the shared `system.md`, `provided/` and selftests.
    The copy in your workspace's `environment/` is for reading and trying things; changing it has no
    effect.
- **Harbor**
  - Yours to change: `instruction.md`, `task.toml`, `solution/`, `tests/` and the task's own
    `environment/` (files to copy in, steps added to its Dockerfile, its compose services).
  - Not yours: the direction's base image. Keep the Dockerfile's `FROM` line as it is.

Every fact the checks require must follow from the request, the tools and their data. If the world
lacks something a good task needs, say so with `trajevo note`; a build assignment can add it.

## 4. Check, submit, improve

Iterate quickly with `trajevo check tasks/<name>` (or `--replay-only`): the reference must pass and
doing nothing must fail. On the harness track, run `trajevo check --ablate tasks/<name>` once right
before your first `trajevo submit` (it runs in parallel and takes seconds) and fix any unrequired
reference write step it flags so `verify.py` does not fail review on `behavior_in_tests`. Then
`trajevo submit tasks/<name>`, in the background. The report has the copy checks, the judge's review
(blocking criteria reject the task), the reference, doing nothing and the run's model's tries with
their transcripts. Fix the task when the task is at fault; a task the model never passes yields no
training data. When the report says a task does not count because the model passes it too often (or
too rarely), change it as the report says, under the same name. When your task is accepted and
counts, the host ends this session. Before you end, `trajevo note` what worked.

## Rules of the run

- Never read or print credentials or configuration files (`configs/`). Never change other runs,
  other assignments' workspaces, or anything in the run's `evidence/` (frozen tasks, verdicts, the ledger).
- Use Docker only through `trajevo`.
