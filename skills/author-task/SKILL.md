---
name: author-task
description: Extend Harbor create-task for business scenarios; author tools, users, verifiers, and revise native TrajEvo tasks from calibration evidence.
---

# TrajEvo task authoring

Use the installed **create-task** skill for Harbor layout, environment, reference solution and verifier design.
Use **rewardkit** when composing programmatic checks or judge criteria. This skill supplies only TrajEvo-specific requirements.

This is unattended authoring: infer task-design choices from the scenario. The Harbor CLI is an optional scaffolding helper; if unavailable, write the native files directly using create-task's guidance. The author container has no Docker access: submit checks and calibration to the host instead of invoking harbor run/start-env yourself. Write shell scripts with LF line endings. Install verifier dependencies in environment/Dockerfile; do not rely on downloading them during offline verification.

Read the scenario as exploratory analysis, including sources and uncertainty. Choose the
task's interaction, supplied skills/MCP, inputs and checks when the scenario leaves these open.
Only explicit canonical delivery hints bind the host's task-type check; prose suggestions do not.
Use fresh business settings and task structures, not copies or lightly reparameterized source tasks.
Do not paste the feedback or its source cases into a task. Keep benchmark names, source-case
identifiers, source URLs and source answers out of task content, including task.toml; keep
benchmark provenance in host-side feedback/logs. Ordinary material citations remain allowed.

Use `FROM trajevo-runtime:24.04` in environment/Dockerfile. This approved shared image
preinstalls Claude Code 2.1.201, Codex CLI 0.164.0, Python, Node.js, Git, build tools and
Reward Kit 0.2.0. Do not reinstall these tools. Only add task-specific dependencies at
build time; other FROM images and external COPY --from images are refused. These runtime
requirements override generic upstream scaffolding examples that use plain Ubuntu.
Use ordinary Dockerfile instructions and COPY scripts/assets from environment/; custom
frontends, ONBUILD triggers and heredoc instructions are outside the supported build format.

Create `tasks/<lowercase-name>/` directly in native Harbor format:
- `task.toml`: `[task] name`, `[metadata] mode = "single"|"multi"`, `workdir_name`, optional `language`; multi-turn tasks need `max_turns`.
- `instruction.md`, `environment/Dockerfile` and public environment inputs.
- `environment/workspace/` is optional; a pure tool task can have an empty workspace.
- Optional `environment/skills/`, `environment/mcp/servers.json` and service data. MCP commands use `{mcp_dir}` and `{workdir}` placeholders. Tools are an execution interface; do not assume benchmark tools themselves are MCP servers.
- `solution/solve.sh` solves the task; environment variables `WORKDIR`, `MCP_DIR`, `SOLUTION_DIR`, `PYTHON` locate runtime paths. Optional `solution/transcript.md` supplies the oracle's conversation evidence.
- `tests/test.sh` is the actual verifier, used unchanged for calibration and export.
- `user_sim.md` for multi-turn tasks only; it stays private to the simulator.

The Docker build context is `environment/` excluding `mcp/`: the runtime stages MCP
services and their data separately, outside the agent's file access. Do not COPY MCP
files into the image or workspace. Persist tool state under `{mcp_dir}` (for example,
next to the server script), and read its final state through `MCP_DIR` in the verifier.
Only workspace and MCP files are collected after execution; changes in `/tmp` or other
container paths are discarded. The reference solution follows the same persistence contract.

Material collection is optional. Record external sources in `[[metadata.data_sources]]` with `file` relative to environment/, optional `material` relative to materials/, and `use` (`as_is`, `excerpt`, `reference`, `generated`). Declared as_is/excerpt material is checked; no file quota exists. Never claim generated data was collected.

## Verifier contract

Run in the task runtime, with the final workspace as cwd. `/tests` and `/logs/verifier` follow Harbor conventions. Portable scripts can use `TESTS_DIR` and `VERIFIER_LOG_DIR` (fall back to those absolute paths). `WORKDIR`, `MCP_DIR`, `INITIAL_MCP`, `INITIAL_WORKSPACE`, `TRANSCRIPT`, `PYTHON` are also provided during TrajEvo calibration.

Write `reward.json` containing `{"score": 0.75, "passed": false, "checks": [{"id": "no_unrelated_updates", "passed": false, "reason": "..."}]}` to the verifier log directory. `score` is partial credit in [0,1]; `passed` expresses the task's full success condition. A high partial score does not imply success. A standard Harbor `reward.txt` is also supported: exactly 1 means passed. Exit 0 for a completed evaluation, including a failed answer; nonzero means verifier failure, not a scored zero.

Native Reward Kit numeric dimension outputs are supported directly: all dimensions must equal 1 for strict success, while `reward` is the partial score if supplied. A binary `task_completed_correctly` dimension can explicitly define success separately from `partial_credit`. The shared runtime preinstalls harbor-rewardkit 0.2.0. Use `rewardkit /tests --workspace "$WORKDIR"` in test.sh, rather than uvx downloading at verification time; output defaults to /logs/verifier/reward.json. Reward Kit errors in reward-details.json remain unscored.

For LLM or agent judge TOMLs, the host detects `[judge]` and provides a recording model proxy with placeholder keys; custom model-calling verifiers declare `verifier_model = true` in [metadata]. The gateway holds the real credential, and the verifier has no general internet route. Use the configured model; bake dependencies into the task image. This runtime is a TrajEvo adapter around Harbor layout; standalone Harbor execution needs corresponding MCP/dialogue/input integration.

Prefer deterministic state/constraint assertions. Use judge criteria only where needed, through Reward Kit. Build dependencies into the runtime; attempts and verification run offline. Keep tests, reference answers and user goals outside `environment/`.
Check required updates, incorrect parameters, unauthorized actions and untouched unrelated records. Include task-specific negative controls when useful. Correct refusal tasks may preserve initial state; do not force every untouched-state baseline to score zero.

Use `trajevo-env check NAME`, then `trajevo-env calibrate NAME --wait`. Read `reports/NAME/rN.md` and the linked transcripts/check results. Fix an invalid oracle or verifier first; use solver evidence to adjust task difficulty. The host owns snapshots, runs, verdicts and acceptance. Finish when status.target_reached is true or the task/round/time budget is exhausted. When target_trajectories is set, the goal is the global number of exportable SFT records, not the accepted-task count; inspect global_trajectories and continue writing fresh tasks within the budget if needed.

Retrying an unchanged incomplete submission preserves its paid executions and reruns only missing verification. Changing task files invalidates that submission's cache. Infrastructure/verifier job failures have a bounded per-task budget (`execution.infra_retries + 1`); repeated failures reject the task without inventing a score.
