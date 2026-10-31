# TrajEvo

[简体中文](README.md) | English

TrajEvo produces agent training tasks and trajectories from business requests, reference material, evaluations, or historical statistics. Agents interpret inputs and design tasks; the framework is not tied to a fixed dataset list.
Models use skills to explore business scenarios, design environments and tasks, and revise them from calibration reports. The host handles contamination checks, isolation, snapshots, retries, and export.

```text
Scenario feedback → task and environment authoring with skills → checks → calibration and revision → export
```

Supports single-turn tasks, simulated-user multi-turn dialogue, file tasks, and tool-only tasks. Material collection is optional.

## Quick start

Requires Python 3.11+, Docker, and a working Claude Code CLI on the host. Run these commands from the repository root with your Python environment activated.

```bash
python -m pip install -e ".[dev]"
```

### Configure

Edit and use [configs/default.yaml](configs/default.yaml) directly; copying it is optional when keeping multiple experiment configurations.
Copy [configs/exec.example.yaml](configs/exec.example.yaml) to `configs/exec.yaml` and configure your model endpoint. The local copy is ignored by Git.
Select execution with `executor.backend: docker` and `executor.config: configs/exec.yaml`. Code assembles CLI, MCP, and resume arguments as needed.

The default model is **deepseek-v4.1-flash-1017**, with optional role and solver overrides. The endpoint serves the model; Claude Code is the harness calling it.
The host feedback CLI reads endpoint and credential environment variables. Execution gateways use exec.yaml:

| Setting | Purpose |
|---|---|
| `ANTHROPIC_BASE_URL` | Compatible API base URL for the host CLI |
| `ANTHROPIC_AUTH_TOKEN` | Host feedback/collection CLI credential |
| `endpoints.main.upstream` | Model endpoint in exec.yaml; replace the reserved example domain |
| `endpoints.main.api_key` | Key read directly by the execution gateway, independent of the host CLI credential |
| `model` / `harness.solve_model` | Global model and optional solver override |
| `hub.target_trajectories` | Global qualifying SFT record target, default 16 |
| `leakage.benchmark_labels` | Current dataset names/aliases for name checks; empty by default |

Fill each endpoint's api_key directly in the local exec.yaml. Authors, solvers, and simulated users can select different endpoints and keys.
Only the host gateway reads real keys; container settings use placeholder credentials. exec.yaml is ignored by Git.

Host feedback/collection uses agents.settings.env in the main config or the current terminal environment, independently of execution credentials.
To use terminal variables, replace the URL below and enter the host CLI key:

PowerShell:

```powershell
$env:ANTHROPIC_BASE_URL = "https://model-endpoint.example"
$env:ANTHROPIC_AUTH_TOKEN = [System.Net.NetworkCredential]::new("", (Read-Host "API token" -AsSecureString)).Password
```

Bash:

```bash
export ANTHROPIC_BASE_URL="https://model-endpoint.example"
read -rsp "API token: " ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_AUTH_TOKEN
```

**All host paths resolve against the command's initial working directory.** CLI `--out runs/demo` writes to runs/demo/ under that directory;
`prompts_dir: prompts` reads author templates from its prompts/ directory. The YAML file's location does not change this base.
The default configuration assumes the repository root as cwd. See the [configuration reference](configs/README.md) (Chinese) for every field.

### Prepare shared images

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.yaml
```

Shared runtime and author images reuse preinstalled Claude Code, Codex CLI, Python, Node.js, Git, build tools, and Reward Kit.
Tasks derive from `trajevo-runtime:24.04` and add their own dependencies at build time. Prepare images before execution; common tools are not reinstalled inside every task.
Codex CLI is installed, but the native Codex harness adapter is not implemented. The current execution adapter uses Claude Code.
Local image reuse uses Docker's `docker` builder driver. On Linux, configure host gateway addresses reachable from containers.

### Run the complete pipeline from scratch

After configuring credentials and preparing images, describe the goal with --prompt. It accepts a bare path or a mixture of instructions, paths, and URLs:

```bash
trajevo data --config configs/default.yaml --prompt "datasets/" --out runs/demo
```

One feedback session explores inputs and identifies scenarios. Authors then create, check, validate, and revise tasks before task and trajectory export.
You can also describe business goals and reference several files. No source template or separate flags for evaluations and historical statistics are required.
Relative paths use the invocation directory. A bare existing path is also copied into the feedback session; the agent resolves paths and URLs embedded in prose.
Raw inputs and reference texts stay outside author and solver inputs. Authors receive scenario analysis from feedback. Configure provenance names in leakage.benchmark_labels.

The default target is 16 qualifying SFT records. Feedback, reference texts, logs, and generated data all live under the --out directory, runs/demo/ here.
Extract a reference corpus when source evaluation tasks exist. Business-only requests can proceed without one, with an explicit reason why external task comparison is not applicable. Label and private-answer checks still apply; extraction failures cannot silently become not_applicable.
inputs.json records the request, invocation directory, reference scope, and corpus digest. Data reuses prepared inputs; changed requests require a new --out instead of silently ignoring new instructions.

### Prepare feedback and reference texts before authoring

Alternatively, inspect feedback before authoring. Include paths to evaluations or historical statistics in --prompt:

```bash
trajevo feedback --config configs/default.yaml --prompt "datasets/" --out runs/demo
```

One session writes feedback.md, a reference-scope declaration, and source task texts when applicable. Validated outputs share the --out directory; per-attempt logs remain in feedback.runs/.
The CLI reports paths, extracted counts, and reference scope. No existing corpus is required. Keep outputs separate from raw inputs.

### Author, calibrate, and export

```bash
trajevo data --config configs/default.yaml --out runs/demo
```

Each scenario author uses create-task/rewardkit and other skills as needed to create tasks, environments, reference solutions, and verifiers, then revises from reports. Authors choose interaction, skills/MCP, material collection, and meaningful variations while following explicit user requirements.
The target counts final qualifying sft.jsonl records: accepted task, strictly successful attempt, clean trajectory, and valid length.
Revision, time, and optional task-count budgets remain hard limits. The default has no per-scene task-count cap that could block a single scene's trajectory target. If a budget is exhausted first, existing results are kept and the shortfall is reported.

One --out directory holds one generation run. To continue it, explicitly run `trajevo data --config configs/default.yaml --out runs/demo --resume`; completed tasks, snapshots and calibration results are reused.
Use a new output directory when feedback, models, or dataset versions change.
Select scenarios with `--scenarios 1,3`; resume requires unchanged feedback, scene selection, and input provenance. Missing or changed reference texts cause an error.

## Outputs and reuse

All persistent outputs below live under the CLI --out directory; YAML does not select their location:

```text
runs/demo/
  feedback.md                      Current feedback
  inputs.json                      Request and reference-scope record
  benchmark_texts/                 Host reference index when applicable
  feedback.runs/<attempt>/          Per-attempt feedback and logs
  data.json                        Run record
  scenarios/sNN/                   Author workspace, revision snapshots, state, calibration evidence
  export/
    tasks/                         Accepted task and environment source files
    sft.jsonl                      Qualifying training records
    rollouts.jsonl                 Graded calibration attempts, including failures
    stats.json                     Task and solver calibration statistics
    summary.json                   Target, actual count, shortfall, filtering statistics
    pairs.jsonl                    Optional preference pairs
```

Environment contents are retained: Dockerfiles, initial inputs, skills, MCP source, and data remain in workspaces, snapshots, and accepted task exports.
Post-execution workspace and MCP state are saved separately for each attempt. Copy exported tasks into a new batch to extend them. Docker images are cached, not automatically archived as image packages.
See [directories and resuming runs](docs/repository-layout.md) and [environment persistence and reuse](docs/environments.md) (Chinese).

summary.json reports target_reached and remaining_trajectories. Concurrent executions may produce surplus records; raw evidence is retained and SFT export is capped at the target.
The feedback agent can propose soft scene expectations from user preferences; unspecified counts are shared, and approximate counts are normalized to the total. Export prioritizes the planned distribution and lets other scenes fill shortfalls.
scenario_expectations_reached separately reports scenario coverage. The global count may be met while some scenarios fall short; soft expectations never relax quality requirements.
One solve may produce multiple SFT records through compaction or sub-sessions. stats.json is not an official dataset evaluation score, and solver calibration does not directly estimate student accuracy.
CLI cost figures are estimates; timed-out calls may still be billed.

## Feedback and task contract

One exploratory session writes feedback directly, with no separate extractor or mandatory capability table. Use `## business situation` headings in any language; a single scene can use plain prose.
Bodies may cite sources. Authors create fresh instances, data, tools, and answers. Express interaction and skills/MCP requirements in prose instead of fixed tables. See the [feedback guide](docs/feedback.md) (Chinese).

Tasks use the Harbor layout: task.toml, instruction.md, environment/, solution/solve.sh, tests/test.sh, and optional private user_sim.md for multi-turn tasks.
The same verifier evaluates the reference, nop, and solver and is exported unchanged. Partial credit and strict passed status are separate; nop is diagnostic only. The reference and at least one solver attempt must pass for task acceptance.
The default uses one solver attempt with no difficulty filter. Increase calibrate.attempts for difficulty estimates and optionally configure low/high pass-rate bounds. These describe the configured solver, not student accuracy.
Programmatic verification and Reward Kit model judges are supported, with dependencies installed at build time. MCP/dialogue require TrajEvo runtime integration; directory layout alone does not imply standalone Harbor compatibility.

Final tasks are checked for source overlap, copied spans, configured labels, and leaked private answers. Solvers do not receive tests, reference solutions, or private user goals; MCP files are separately isolated.
These measures cannot prove semantic novelty or exclude structural overfitting. Use independent scenarios to evaluate generalization. Trusted local-test options do not provide container filesystem isolation.

## Documentation and validation

| Document | Contents |
|---|---|
| [Configuration reference](configs/README.md) (Chinese) | Paths, models, targets, budgets, execution, and quality settings |
| [Skills catalog](skills/README.md) (Chinese) | Agent skills and execution component responsibilities |
| [Author guide](skills/author-task/SKILL.md) | Harbor files, verifier and runtime contract |
| [Upstream provenance](skills/harbor-upstream.json) | Pinned skills and licenses |

```bash
python -m pytest -q
```

Tests cover the complete fake-model flow and real Docker/verifier integration; Docker tests require prepared images.
See `trajevo --help` for other commands. Results are JSON: exit 0 means completed, 1 means a check failed or the configured trajectory target was not reached, and 2 means a configuration/tool error.
