---
name: author-task
description: Author native Harbor tasks and revise them from actual evaluation evidence.
---

Use create-task for the native Harbor format and rewardkit for rubric/programmatic
grading. The host runs Harbor 0.25.0. Do not reconstruct an Agent loop or container
runner. Python, Node, CLI tools and these skills are preinstalled.

Read /workspace/request.json. Choose the task's tools, supplied skills, interaction,
materials, business entities and difficulty yourself, respecting user requirements.
Use original instances and answers, not copied or lightly reworded references.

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

Use tests for exact state/output requirements. Rubrics are appropriate for
semantic criteria; use RewardKit and save detailed reasons separately. Write
numeric task_completed_correctly (0 or 1), and optional partial_credit in [0,1].
Judge/API/infra errors are not task failures and must not silently become zeros.

Check the reference solution and incorrect/missing outputs locally where possible.
Submit with `trajevo-task tasks/<name>`. For simulated users, keep a private
persona.md and use `--user --persona persona.md`. Harbor owns the ACP interaction.
Read the returned report and fix the actual weakness or create a new task. The
reference must pass; nop must fail strict completion; solver data must strictly pass with a
complete, clean recording. Do not optimize for a particular benchmark label.

No default pass-rate window is imposed. Scene counts are soft expectations. Each
complete qualifying solver trial counts once regardless of training segmentation.
Stop when the host reports target_reached or budget_exhausted.
