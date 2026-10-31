# TrajEvo

Skill-driven training-task production for **tau2-bench and AutomationBench**. SkillsBench is only a file/layout reference.

`scenario feedback → author session → create-task / rewardkit → check → calibrate → revise → export`

Each business scenario is one agent session. Skills decide what to author, which material to collect (if any), how to verify it and how to revise it. Python owns isolated execution, immutable snapshots, retries, calibration accounting and gateway-trajectory export. Pure tool tasks are supported.

Requires Python 3.11+. Install: `pip install -e ".[dev]"`.

Prepare the approved shared runtime once:

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.example.yaml
```

The runtime explicitly installs Claude Code 2.1.201 and Codex CLI 0.164.0, plus Python, Node.js,
Git, build tools and Reward Kit. It no longer depends on a SkillsBench image. Tasks use
`FROM trajevo-runtime:24.04`; other external base images and external `COPY --from` images
are rejected. Author, solver, oracle and verifier reuse this cached runtime. Task-specific
dependencies are installed only while building the task image. Installing Codex CLI does not
complete its harness adapter; the verified execution adapter currently uses Claude Code.
The preparation command also builds the thin author image. Task execution fails with
preparation instructions if the shared runtime is missing; it does not install common tools
on demand. Local cached images require a Docker builder using the `docker` driver.

```bash
trajevo feedback --config config.yaml --benchmarks benchmarks.md --texts-out benchmark-texts --out feedback.md
trajevo data --config config.yaml --feedback feedback.md --iter 1
```

Feedback uses one exploratory `feedback` skill session. Sections are `### 场景 N：具体业务场景`,
such as an out-of-stock order's substitution/refund or a discrepancy across expense records.
Their bodies may freely discuss evidence, benchmark names, source links and failure examples.
There is no second extractor and no mandatory capability table. Optional exact delivery hints
(`交互`: `单轮`/`多轮`, `是否带 skills` / `是否带 MCP`: `是`/`否`) bind task-type checks;
omitted or ambiguous hints leave the author free to choose. Without student evaluation results,
the skill should distinguish design hypotheses from measured failures.

Task authoring requires a nonempty `benchmark_texts_dir`; feedback alone does not.
The host screens final task instructions, metadata, environment, tests and reference answers
for benchmark overlap, long copied spans and benchmark labels, and checks private answers
against agent-visible content. Source cases must be replaced with fresh instances, data,
tools and answers. These text checks and execution isolation cannot establish semantic
novelty or guarantee zero overfitting. Each feedback run keeps its output, logs, timing and
CLI cost estimate under `<feedback-stem>.runs/<unique-run>/`; the estimate is not a provider bill.
See [method references and design](docs/scenario-feedback.md).

Configure author containers with `hub.env_command`, solver/reference execution with `executor.command` and `executor.solve_command`, and isolated verification with `execution.runtime_command` (exec-docker `check --dir {dir} --dockerfile {dockerfile}`). `configs/default.yaml` is a configuration template; configure exec.yaml, credentials and benchmark texts before running. `hub.local_session` and `execution.local_verifier` are explicit trusted-test options, without filesystem isolation.

Tasks use the Harbor directory layout with a TrajEvo runtime/dialogue adapter. They have `task.toml`, `instruction.md`, `environment/`, `solution/solve.sh`, `tests/test.sh`, and optional private `user_sim.md`. Standalone `harbor run` requires adapting MCP, dialogue and verifier inputs; it is not claimed by this export. There is no internal task.json or legacy scenario pipeline. See skills/author-task/SKILL.md for metadata and verifier contracts. Vendored upstream create-task/rewardkit versions are recorded in skills/harbor-upstream.json. Harbor multi-step tasks are distinct from simulated-user multi-turn dialogue; this version uses single Harbor tasks with TrajEvo's dialogue adapter.

The same authored verifier runs on the oracle, untouched baseline and solver final states, and is exported unchanged. `reward.json` supports numeric `score` with explicit boolean `passed`, or native Reward Kit dimensions (all must equal 1; an explicit binary `task_completed_correctly` may define success separately). Standard reward.txt passes only at 1. Partial credit does not imply success. Runtime failures remain unscored; unchanged submissions preserve paid executions and retry only missing work. Failed jobs have a per-task budget of `execution.infra_retries + 1`. The oracle must pass; solver strict pass rate must lie in the configured range. The untouched baseline is diagnostic only.

The Ubuntu 24.04 harness preinstalls Reward Kit 0.2.0; use `rewardkit /tests --workspace "$WORKDIR"` without verify-time downloads. Judge TOMLs or `[metadata] verifier_model=true` receive a model-only recording proxy and placeholder credentials. Verification has no general internet route. Check containers are named and cleaned up after inner or outer timeouts. Production author containers mount reports read-only. On native Linux configure `hub.bind_host`, exec config `docker.gateway_bind_host` and `env.gateway_bind_host` to the reachable Docker bridge address; this run is verified on Windows + Docker Desktop.

`runs/iter-NNN/scenarios/<s>/rounds/<task>/rN/snapshot/` is the native immutable task. Execution handoffs omit tests and reference solutions; simulator instructions are withheld from the solving agent. Containers, credentials and host calibration state stay outside author sessions. The leakage scanner checks benchmark contamination and private-content copying; it is not a substitute for execution isolation.

Exports: `sft.jsonl` (accepted tasks, strictly passed and clean attempts), `rollouts.jsonl` (graded attempts), `tasks/` (verbatim accepted snapshots), `stats.json`, `summary.json`; optional `pairs.jsonl`. Full model context is reconstructed from the recording gateway, including compaction and subagent segments. Simulator calls are excluded from SFT.

Other commands: `check-env`, `handoff`, `trace`, `leakage`, optional `collect`. All commands print JSON. Exit 0 means completed, 1 means a check failed, 2 means configuration/tool error; inspect export counts to confirm the production target was reached.

Run tests: `.venv/Scripts/python -m pytest -q`. Local fake-model tests exercise the complete scenario/service/solver/verifier/export flow; Docker tests require the configured base image.

Current implementation and validation: [0.9 report](docs/implementation-0.9.md).
Configuration entry points: [configs](configs/README.md). Skill responsibilities: [skills catalog](skills/README.md).
Current paths, iteration semantics and proposed run layout: [directory conventions](docs/repository-layout.md).
The previous [0.8 report](docs/implementation-0.8.md) describes an archived trial and its older contracts.
