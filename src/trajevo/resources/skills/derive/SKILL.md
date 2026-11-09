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

## 1. Read the parent

Its request, data, reference solution and checks; then the transcript: how the solver went about
it, where it hesitated, what it got wrong before it got it right, what it never had to do.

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

Changing names and numbers is not a new task, and the host refuses a request that mostly repeats an
accepted one. Claim it in one line (`trajevo claim "<how yours differs>"`); it prints the other
claims, so change course if one is too close.

## 3. Change the copy

Keep the directory name. The world stays as it is:

- **Harness**: your task runs on the parent's environment as it was; changes to `environment/` have
  no effect. Vary the task: its `seed/` data, `instruction.md` or `persona.md`, `solution.json` and
  `tests/verify.py`.
- **Harbor**: keep the `FROM` line of the Dockerfile; add what your task needs in its own
  `environment/`, and change the instruction, solution and tests.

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
