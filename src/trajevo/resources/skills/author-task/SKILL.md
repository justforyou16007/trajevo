---
name: author-task
description: Author native Harbor tasks and revise them from actual evaluation evidence.
---

Use create-task for the native Harbor format and rewardkit for rubric/programmatic
grading. The host runs Harbor 0.25.0. Do not reconstruct an Agent loop or container
runner. Python, Node, CLI tools and these skills are preinstalled.

Read /workspace/request.json. Choose the task's tools, supplied skills, interaction,
materials, business entities and difficulty yourself, respecting user requirements.
Design instances, answers and checks independently from those business needs and capabilities.
Reference benchmark questions must never be used as generation seeds: paraphrasing, translation,
entity/number substitution, reordered steps and difficulty variants are prohibited. A source check
passing is not permission to use a rewritten original. Revisions may improve your own independently
authored tasks; preserve actual business inputs the operator explicitly asked to use.

Use the optional task-audit skill for nontrivial acceptance checks, suspected grading
loopholes or reports that suggest valid work was rejected. It helps choose concrete
counterexamples and separate checker defects from genuine solver capability gaps.

Write tasks/<name>/ with native task.toml, instruction.md, environment/,
solution/solve.sh and tests/test.sh. Write LF shell scripts. Use an approved base
from request.json.approved_images; task-specific dependencies belong in the Dockerfile. The host
owns Docker, so submit rather than trying to use a Docker socket.
The approved runtime has Python 3, Node, git, curl, jq, bash, tmux, Claude Code,
Codex and RewardKit. WORKDIR is /app. There is no need to inspect framework source.

Minimal baseline for a file-output task (adapt materials and checks freely):

```toml
# task.toml -- root fields come before tables
schema_version = "1.4"
artifacts = ["/app/result.json"]
[verifier]
environment_mode = "separate"
```

Leave [agent].timeout_sec unset unless the user explicitly requests a timed task;
Harbor then lets the solver finish without an execution deadline. Do not copy short
timeouts from format examples. The separate verifier uses Harbor's native default
(600 seconds); increase verifier.timeout_sec for expensive checks or rubric judges.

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

Write instruction.md and solution/solve.sh using /app paths. tests/test.sh can
simply run `python3 /tests/check.py`; that script compares /app/result.json with
the privately derived expected answer and writes numeric
`{"task_completed_correctly": 0 or 1}` to /logs/verifier/reward.json.
A missing/wrong solver output is score 0. Missing checker dependencies, missing
required input artifacts, service or judge errors should raise instead.
Do not put `error`/`errors` keys in reward-details.json for a wrong or missing
output: the host reads them as a grader failure and leaves the trial unscored.
Use a key such as `reason` for the explanation.
The host runs oracle, nop and solver automatically after submission; you do not
need to launch Harbor or create a solver trajectory inside the author container.
Use the default public network baseline unless the host explicitly supports the
requested isolation policy. An offline business task can use only local materials
while the harness still reaches its model gateway. Docker Desktop may reject
network_mode="no-network"; inspect host diagnostics and revise unsupported policies.
Leave environment.docker_image unset when the Dockerfile adds task-specific
inputs: setting a prebuilt image makes Harbor skip that build. Keep test fixtures
in the verifier image or declare the needed input/state as an artifact and check
it independently. Do not assume the verifier inherits agent filesystem changes.
Use privately derived expected results for fixed-input checks; copying entire
public inputs into tests/ can trigger the private-material copy guard.

Use a separate verifier: [verifier] environment_mode = "separate". Put verifier
dependencies and grading files in tests/Dockerfile, normally FROM the approved
runtime image and COPY . /tests/. The agent image contains only public inputs.
Declare all workspace outputs and tool-state exports needed by grading as root
`artifacts` in task.toml. For example artifacts = ["/app/result.json"]. A separate
verifier gets these artifacts, not the running Agent's whole filesystem.

Keep tests, reference solutions and private user goals out of environment/ and
target-visible files. Keep private tool data in separate Compose services/build
contexts; main must not COPY or mount those private directories. Collect service
state with native verifier.collect hooks and service-specific artifacts.

## Judging what the agent says, or what it delivers

A scene's `form` (request.json) says how its tasks are judged:

- `final_answer`: by the agent's final answer (a question, an inquiry, a recommendation).
- `terminal_output`: by lines the agent prints.
- `files`: by files it delivers (declared `artifacts`).
- `service_state`: by the state it leaves in a service it worked through (Compose services, MCP
  tools; collect the state with `[[verifier.collect]]`).
- `simulated_user`: in a conversation with a simulated user (`--user --persona`), judged by a
  delivered file or service state.

For `final_answer` and `terminal_output`, do not require a file and do not build terminal
capture. Grade the solver's logs: copy terminal_output.py from this skill's directory into
tests/ and add this hook to task.toml, with no other artifact needed for that output:

    [[verifier.collect]]
    command = "mkdir -p /logs/artifacts/solver; for f in trajectory.json oracle.txt; do p=/logs/agent/$f; if [ -f $p ] && [ ! -L $p ]; then cp $p /logs/artifacts/solver/; break; fi; done; true"

In the check, give `printed_lines` a regex for every line the answer may contain. It returns those
lines from the newest command output that has any, otherwise from the newest reply, otherwise []
(a nop has no logs, so it scores 0). Grade only these lines; never parse the raw log, because
solvers often wrap a correct answer in prose or code fences:

    from terminal_output import printed_lines
    lines = printed_lines(r"SO-\d+|Total: \d+\.\d{2}")

Task instructions and the commands themselves are not part of the logs it reads, so format
examples and printed scripts cannot match. This does not cover simulated-user (`--user`) runs,
whose logs differ: require a file there.

For `final_answer`, grade `final_answer()`: the agent's last non-empty reply (the reference
solution's answer is what solve.sh writes to stdout; a nop has none and scores 0). Ask for the
answer in the instruction without dictating prose, then check exactly what must be right:

    from terminal_output import final_answer
    answer = final_answer()
    ok = re.search(r"ACC-2291", answer) and "48,300.00" in answer.replace("$", "")

When correctness is semantic (an explanation, a recommendation, a policy-grounded decision), write
the answer to a file in the verifier first (`python3 /tests/save_answer.py`, which writes
`final_answer()` to /app/answer.md) and let a RewardKit judge read only that file, with the private
criteria in the judge's TOML. Pin the decisive facts with programmatic checks as well, so a fluent
but wrong answer cannot pass.

The reference solution must reach its answer the way an agent would: solve.sh reads the task's
materials or calls its tools, applies the rule and prints the answer it derived. A solve.sh that
only prints a fixed answer is rejected as a hardcoded solution. Every fact a check requires (an
identifier, a number, a field to cover) must be asked for in the instruction, every conclusion
the instruction allows must be gradable, and the decisive holding itself must be checked, not
only words around it. Accept only exact equivalents of a number (0.05% and 千分之零点五, not 0.5%).

Use tests for exact state/output requirements. Rubrics are appropriate for
semantic criteria; use RewardKit and save detailed reasons separately. Write
numeric task_completed_correctly (0 or 1), and optional partial_credit in [0,1].
Judge/API/infra errors are not task failures and must not silently become zeros.

Check the reference solution and incorrect/missing outputs locally where possible.
Submit with `trajevo-task tasks/<name>`; it returns at once. For simulated users, keep a
private persona.md and use `--user --persona persona.md`. Harbor owns the ACP interaction.
The evaluation report arrives later as a host message: read it, the solver transcripts it
lists and the verifier output, then fix the actual weakness or create a new task. Record what
you learn with `trajevo-notes`. The reference must pass; nop must fail strict completion;
solver data must strictly pass with a complete, clean recording. Do not optimize for a
particular benchmark label.

No default pass-rate window is imposed. Scene counts are soft expectations. Each
complete qualifying solver trial counts once regardless of training segmentation.
Stop when the host reports that production finished, or declare the scene finished with
`trajevo-task --status done --note "<why>"`.
