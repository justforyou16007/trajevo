# TrajEvo

[简体中文](README.md) | English

TrajEvo produces agent training tasks and execution trajectories for **tau2-bench and AutomationBench**. Models use skills to analyze business scenarios, author tasks, and revise them from calibration results. Python handles contamination checks, isolated execution, submission snapshots, retries, and export.

```text
Scenario feedback → author tasks with skills → checks → calibration → revision → task and trajectory export
```

Current version: **0.9.0**. Supports single-turn tasks, simulated-user multi-turn dialogue, file tasks, and tool-only tasks. Material collection is optional. SkillsBench is a format reference, not a target benchmark.

## Quick start

Run the commands below from the repository root with your Python environment activated.

### 1. Set up the environment and configuration

- Python **3.11+**.
- Docker; tested on Windows with Docker Desktop. Local image reuse uses a builder with the `docker` driver.
- A working Claude Code CLI and model credentials on the host. Feedback runs on the host; a CLI installed in the container does not configure the host CLI.

```bash
python -m pip install -e ".[dev]"
```

Copy the two configuration templates:

| Template | Local configuration | Purpose |
|---|---|---|
| `configs/default.yaml` | `configs/local.yaml` | Models, role skills, inputs, authoring budgets, calibration, and export |
| `configs/exec.example.yaml` | `configs/exec.yaml` | Model endpoints, harness, simulated user, images, and container resources |

Set the models, endpoints, and credential environment variables referenced by the configuration. For custom model endpoints, configure both the host CLI and the execution side; changing exec.yaml alone does not change the host feedback endpoint.

Relative paths in the main configuration resolve against **its configs/ directory**. This example puts working data in a sibling directory, `../trajevo-work/`, outside the repository:

```yaml
# configs/local.yaml: replace these fields in the template; keep the other settings.
run_root: ../../trajevo-work/runs/demo
feedback: ../../trajevo-work/runs/demo/feedback.md
benchmark_texts_dir: ../../trajevo-work/benchmarks/task_texts
sandbox_root: ../../trajevo-work/cache/agents
results_dir: null
```

The contamination index must be outside run_root. Keep sandbox_root outside both the repository and run_root. See the [configuration guide](configs/README.md) (Chinese). On native Linux Docker, also set `hub.bind_host`, execution configuration `docker.gateway_bind_host`, and `env.gateway_bind_host` to a host address reachable from containers.

### 2. Prepare the shared runtime images

```bash
python skills/exec-docker/scripts/run_docker.py images --config configs/exec.yaml
```

This prepares the shared runtime and thin author image, with Claude Code **2.1.201**, Codex CLI **0.164.0**, Python, Node.js, Git, build tools, and Reward Kit **0.2.0** preinstalled. Tasks use `FROM trajevo-runtime:24.04` and add only task-specific dependencies when building their images.

Execution requires the shared runtime to be prepared; it does not install missing common tools on demand. Codex CLI is installed, but **the native Codex harness adapter is not implemented**. The current execution adapter uses Claude Code. Approved base images are managed in the host execution configuration.

### 3. Generate scenario feedback and benchmark reference texts

Create `benchmarks.md` at the repository root describing the target benchmarks, sources or versions, and questions to investigate. Existing evaluation results can also serve as input.

```bash
trajevo feedback --config configs/local.yaml --benchmarks benchmarks.md --texts-out ../trajevo-work/benchmarks/task_texts --out ../trajevo-work/runs/demo/feedback.md
```

Use `--texts-out` when preparing per-task benchmark texts for the first time; omit it if a usable index already exists. The host recursively indexes txt files under benchmark_texts_dir. Verify source versions and coverage yourself; the file count is not the official task count.

For existing evaluation results, pass `--results PATH` or set results_dir in the main configuration. Historical inputs can be supplied explicitly with `--previous-stats` and `--previous-feedback`. Feedback alone needs no preexisting index; task authoring and standalone collection require a nonempty index.

### 4. Author, calibrate, and export

```bash
trajevo data --config configs/local.yaml --iter 1
```

This reads the configured feedback and starts one author session per business scenario to create, check, calibrate, and revise tasks. Select scenarios with `--scenarios 1,3`. If feedback is missing, inputs such as `--benchmarks`, `--results`, or configured results_dir can generate it first.

**`--iter` is a manual identifier.** Reusing run_root and the identifier resumes existing state. Use a new run_root when inputs, models, or benchmark versions change. The program does not automatically advance iterations, train a student, or run official benchmarks. Task-local r0/r1 directories represent revision rounds, separate from the top-level identifier.

## Output locations

With the configuration above, the main persistent outputs are:

```text
../trajevo-work/
├── benchmarks/task_texts/             Host-only benchmark contamination index
└── runs/demo/
    ├── feedback.md                   Feedback used for this experiment
    ├── feedback.runs/<attempt-id>/    Per-attempt feedback, logs, and results
    └── iter-001/
        ├── data.json                 Authoring run record
        ├── scenarios/sNN/            Workspaces, snapshots, calibration reports, sessions
        └── export/
            ├── tasks/                Accepted task snapshots
            ├── sft.jsonl             Strictly passed, clean training segments
            ├── rollouts.jsonl        Graded calibration attempts, including failures
            ├── stats.json            Task calibration and production statistics
            └── summary.json          Export counts and filtering statistics
```

Enabling `export.pairs` also produces `pairs.jsonl`. SFT uses only qualifying attempts from accepted tasks and excludes simulator calls. Context is reconstructed from the recording gateway, including compaction and sub-session segments.

`stats.json` is not an official benchmark score. Calibration pass rates describe the configured solver model and do not directly estimate the target student's accuracy. Costs in feedback records are **CLI estimates**, not provider invoices; timed-out calls may still incur charges.

The current implementation still uses iter-NNN directories. Run IDs, explicit resume, and input fingerprint validation are proposed changes. Temporary directories also have no single cache configuration entry point yet. See [directory and run semantics](docs/repository-layout.md) (Chinese).

## Scenario feedback and task contract

One exploratory session writes feedback directly. Use the following heading for each scenario, with free-form discussion of evidence, difficulties, rules, and variations:

```markdown
### 场景 1：Reconcile month-end expense records

Match expense claims, invoices, and corporate card records; handle duplicates,
missing receipts, and cross-month charges, then notify employees.
```

`场景` is the parser's heading keyword even when the title and body are English. Bodies may include benchmark names, source links, and failure examples. There is no separate extractor or mandatory capability table. Interaction type and supplied skills/MCP constrain task types only when given as exact optional delivery hints; otherwise the author chooses. Without measured student results, distinguish hypotheses from observed failures.

Authors use [author-task](skills/author-task/SKILL.md), [create-task](skills/create-task/SKILL.md), and [rewardkit](skills/rewardkit/SKILL.md) to write tasks directly in the Harbor layout:

```text
task/
├── task.toml
├── instruction.md
├── environment/
│   ├── Dockerfile
│   ├── workspace/           Optional file inputs
│   ├── skills/              Optional task skills
│   └── mcp/                 Optional tool services and data
├── solution/solve.sh
├── tests/test.sh
└── user_sim.md              Private user instructions for multi-turn tasks
```

The same authored verifier evaluates the reference solution, untouched baseline (nop), and solver, and is exported unchanged. Partial score and strict passed status are separate. The reference must pass; the solver's strict pass rate must fall within the configured interval. Nop is diagnostic only. Programmatic checks and model judges through Reward Kit are supported; install dependencies at build time.

This combines Harbor layout with TrajEvo's MCP/dialogue runtime adapter. Standalone `harbor run` needs corresponding input integration; directory layout alone does not establish direct compatibility. Pinned upstream skill versions and licenses are recorded in the [provenance file](skills/harbor-upstream.json).

## Contamination checks and isolation

- Screen final task instructions, metadata, environment, tests, solutions, and user instructions for benchmark overlap, long copied spans, and labels. Environment files are also checked for reuse and copied private answers.
- Keep benchmark provenance in host feedback and logs. Generated task files, including task.toml, must omit benchmark labels, source-case identifiers, and benchmark answers.
- Solvers do not receive tests, reference solutions, or private simulator goals. MCP service files are isolated separately. Authors request checks and calibration through the host service.
- Task execution has no general internet route; model calls use the recording gateway. Author environments can access the internet to collect material.

Lexical checks and access isolation cannot prove semantic novelty or eliminate structural overfitting. Evaluate generalization on independent scenarios. `hub.local_session` and `execution.local_verifier` are trusted-test options without filesystem isolation.

## Validation and documentation

```bash
python -m pytest -q
```

The latest full regression has **144 passing tests**, including the complete fake-model flow and real Docker/verifier integration. Docker tests require prepared images. This does not mean every path has real-model acceptance coverage. Claude Code follow-up reviews encountered timeouts and endpoint errors, so no passing acceptance verdict has been obtained. See the [0.9 implementation and validation report](docs/implementation-0.9.md) (Chinese).

| Document | Contents |
|---|---|
| [Configuration guide](configs/README.md) (Chinese) | Two configurations, inputs, and relative path rules |
| [Skills catalog](skills/README.md) (Chinese) | Agent skills and execution component responsibilities |
| [Directory and run semantics](docs/repository-layout.md) (Chinese) | Current paths, historical artifacts, and proposed changes |
| [Scenario feedback design](docs/scenario-feedback.md) (Chinese) | Design rationale and method references |
| [Changelog](CHANGELOG.md) | Version history and breaking changes |

Auxiliary commands include `collect`, `check-env`, `leakage`, `handoff`, and `trace`; see `trajevo --help`. Command results are JSON: exit 0 means processing completed, 1 means a check failed, and 2 means a configuration or tool error. Inspect export counts to confirm that the production target was reached.
