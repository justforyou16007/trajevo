---
name: adopt
description: Bring a task an earlier TrajEvo run accepted (a seed from the project's library) up to date and hand it in to this run, where it becomes a parent for derive assignments - offline, keeping it the same task.
---

# An adopt assignment: a seed from an earlier run

Your workspace holds a copy of the seed in `tasks/<name>/`, the world it ran on (harness: its
environment in `environment/`, yours to update and the one it is evaluated on; Harbor: its
Dockerfile on the base image it was built on, which this run builds again when missing) and in
`earlier/` the report and solver transcript from the run that accepted it. `assignment.md` says
which run that was and whether TrajEvo changed the task layout since.

You work offline: do not read the reference material or the run's `references/`, and do not use
the network.

## 1. Bring it up to date

- When `assignment.md` says it was made with an older layout, compare the task and its environment
  with what the harness-task or harbor-task skill describes now and change what differs: file names
  and places, `task.json` or `task.toml` settings, how the verifier reads the trial's output.
- Harness: `trajevo check --environment environment` runs the environment's selftests and lists its
  tools as the host sees them. Fix what fails in the environment itself, keeping every tool and
  data format the task uses.

## 2. Check and submit

`trajevo check tasks/<name>`: the reference must pass and doing nothing must fail. Then
`trajevo submit tasks/<name>`, in the background. This run checks the seed in full: against its own
original tasks, its accepted tasks (a seed must not repeat one) and the judge's review, then the
reference, doing nothing and the solver.

## 3. From the report

- A check against this run's originals or accepted tasks failed, or a blocking review finding: fix
  exactly what it names, as little as it takes.
- The solver failed: read its transcript. A task that passed before and fails now usually has a
  part the update broke; fix that. Do not make the task easier than it was.
- If it can only pass by becoming another task, `trajevo done "<why>"`: a seed is worth having as
  it is or not at all.

When it is accepted the host ends this session. Before you end, `trajevo note` what you had to
change, so later seeds of the same world go faster.

## Rules of the run

- Never read or print credentials or configuration files (`configs/`). Never change other runs,
  other assignments' workspaces, `tasks/`, `evaluations/`, `submissions/` or `ledger.jsonl`.
- Use Docker only through `trajevo`.
