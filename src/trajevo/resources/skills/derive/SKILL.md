---
name: derive
description: Derive a new TrajEvo training task, offline, from a copy of an accepted task and the world it ran on - harder or aimed at another weakness - check it, submit it and improve it from its reports until it is accepted.
---

# A derive assignment: a new task from an accepted one

Your workspace holds a copy of an accepted task (the parent) in `tasks/<name>/`, the world it ran on
(harness: a copy of its environment in `environment/`; Harbor: its Dockerfile on the direction's
base image), and in `parent/` its report and the solver's transcript. `assignment.md` has the
desk's brief, what the reference is like (from the builders), the direction's accepted tasks and
claims, recent rejections and how many revisions you may hand in.

You work offline: everything you need is here. Do not read the reference material or the run's
`references/`, and do not use the network.

## Work in few steps

Every step is a model call, and the calls are what an assignment's time goes into. `assignment.md`
already shows the parent's files (whole when they are small) and, on the harness track, the tools
of its world with their arguments, so:

- Read `assignment.md` once and work from it. Open a parent file only when the page describes it
  instead of showing it, and the solver's transcript for where it struggled.
- Do not read the environment's server sources to learn its tools: the page lists them. Look at
  `environment/seed.py` only when you need the seed format, and a server only when you must know
  exactly how it stores or answers something.
- Write a changed file whole with one `Write` rather than many small edits; write new seed files
  whole too. Do not read a file again that you have just written.
- Get a first version through `trajevo check` and submit it; let the report tell you what to
  improve rather than polishing before anything is judged.

## 1. Read the parent

Its request, data, reference solution and checks (on your page); then the transcript: how the
solver went about it, where it hesitated, what it got wrong before it got it right, what it never
had to do.

## 2. Decide what your task teaches

Something the parent does not. The solver passed the parent, so go further:

- a longer flow, or several goals in one request;
- facts spread over more records, documents or apps;
- exceptions, distractors or records that look in scope and are not;
- one more skill the world supports;
- a customer who is vague, mistaken or withholds something (conversation tasks);
- or aim at another weakness the transcript shows.

On the harness track the task trains tool use, so add a tool-use skill the parent does not ask
for: choosing among similar tools, exact arguments taken from earlier results, a chain where one
result decides the next call, reading before writing, recovering from a tool's error, a policy that
forbids or requires an action, asking the customer for what is missing. Tools no accepted task uses
yet (`assignment.md` lists them) are a good place to go. Say which skill in your claim.

Other ways to differ that a parent rarely has:

- **Another outcome**: the request, in your data, is not allowed, not possible, someone else's to
  decide, or possible only in part. The right work is to find out, leave the rest unchanged, say
  why and offer what can be done or hand it over as the rules say.
- **Trouble on the way**: seed data that makes a call fail the way the world fails (a missing
  field, a record changed meanwhile, a page to fetch next, an id that does not exist), and a
  reference that reads the error and recovers.
- **More to choose from**: offer most of the world's tools (`tools` in `task.json`), or need one
  whose exact use is written only in the world's documents.

Changing names and numbers is not a new task, and the host refuses a request that mostly repeats an
accepted one. Claim it in one line (`trajevo claim "<how yours differs>"`); it prints the other
claims, so change course if one is too close.

## 3. Change the copy

Keep the directory name. Everything in your task's directory is yours to change; the world it runs
on is not.

- **Harness**
  - Yours to change: `instruction.md` or `persona.md`, the task's own `system.md` (add one to
    replace the environment's system prompt for this task), `task.json` (mode, the tools it offers,
    call and turn limits, reasoning, skills), `seed/`, `solution.json` and `tests/verify.py`.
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

`trajevo check tasks/<name>`: the reference must pass and doing nothing must fail. Then
`trajevo submit tasks/<name>`, in the background. The report has the copy checks, the judge's review
(blocking criteria reject the task), the reference, doing nothing and the solver's attempt with its
transcript. Fix the task when the task is at fault; a task the solver cannot pass yields no training
data. When it is accepted the host ends this session. Before you end, `trajevo note` what worked.

## Rules of the run

- Never read or print credentials or configuration files (`configs/`). Never change other runs,
  other assignments' workspaces, `tasks/`, `evaluations/`, `submissions/` or `ledger.jsonl`.
- Use Docker only through `trajevo`.
