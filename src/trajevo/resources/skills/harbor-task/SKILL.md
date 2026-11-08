---
name: harbor-task
description: Write native Harbor tasks - an agent with a terminal, files and real software, judged by the files it delivers or the state it leaves - and revise them from their reports.
---

Use this track when the agent's work needs general tools: a shell, files, real programs. When the
agent should only call business tools, use the harness-task skill instead.

The host runs Harbor 0.25.0 and owns Docker: you write the task, `trajevo submit` evaluates it. The
references in this directory hold the details: `create-task.md` (the native format, step by step),
`rewardkit.md` (verifiers and judges), `audit.md` (finding grading loopholes and checks that reject
valid work).

## A task

`tasks/<name>/` with native `task.toml`, `instruction.md`, `environment/`, `solution/solve.sh` and
`tests/test.sh`. Write LF shell scripts.

Each direction has a base image with its software and real material: build assignments write
`work/<direction>/base/` (a Dockerfile `FROM trajevo-runtime:24.04` and the files it copies) and
build it with `trajevo base build`, which prints its tag. A task's Dockerfile starts `FROM <tag>`
and adds what that task needs. A derive assignment starts from a copy of its parent's whole package,
keeps its `FROM` line and changes the rest. `trajevo-runtime:24.04` has Python 3, Node, git, curl,
jq, bash, tmux, Claude Code, Codex and RewardKit; WORKDIR /app.

```toml
# task.toml -- root fields come before tables
schema_version = "1.4"
artifacts = ["/app/result.json"]
[verifier]
environment_mode = "separate"
```

```dockerfile
# environment/Dockerfile; the context is environment/
FROM trajevo-runtime:24.04
USER root
COPY input.csv /app/input.csv
RUN chown -R agent:agent /app
USER agent
WORKDIR /app
```

```dockerfile
# tests/Dockerfile; the context is tests/
FROM trajevo-runtime:24.04
USER root
COPY . /tests
WORKDIR /app
```

- Leave `[agent].timeout_sec` unset unless the request asks for a timed task. The separate verifier
  has Harbor's default 600 seconds; raise `verifier.timeout_sec` for slow checks or judges.
- Use a separate verifier. Declare every output and state export the grading needs as root
  `artifacts`; collect service state with `[[verifier.collect]]`. The verifier does not see the
  agent's filesystem otherwise.
- Keep tests, reference solutions and private goals out of `environment/` and agent-visible files.
- `tests/test.sh` writes numeric `{"task_completed_correctly": 0 or 1}` (and optional
  `partial_credit`) to `/logs/verifier/reward.json`. A wrong or missing output is 0; a broken checker,
  judge or service raises instead. Never put `error`/`errors` keys in reward-details.json for a wrong
  output: they mean the grader failed. Use `reason`.
- Leave `environment.docker_image` unset when the Dockerfile adds inputs; the default public network
  is fine (the solver still reaches its model).

## What is judged

By the files the agent delivers (`artifacts`), or by the state it leaves in a service in the
container (`[[verifier.collect]]`). The reference solution reaches its result the way an agent
would: solve.sh reads the materials, applies the rule and writes what it derived; one that prints a
fixed answer is rejected. Every fact a check requires must be asked for in the instruction, and the
decisive result itself is checked, not words around it. Use tests for exact requirements and a
RewardKit judge for semantic ones, with the decisive facts pinned by exact checks too.

## Check and submit

`trajevo check tasks/<name>` runs the reference and doing nothing as native Harbor jobs, without the
solver and without counting: the reference must pass and doing nothing must fail. Then
`trajevo submit tasks/<name>` (in the background: it takes minutes). The report says
what the review, the reference, doing nothing and the solver did, with the solver's transcript.
Revise from what actually happened.
