# TrajEvo

[中文](README.md)

Turn free-form requests, local paths or URLs into new agent tasks, verify them in real containers, and export training trajectories. Inputs are not tied to a particular benchmark.

Paseo manages host analysis and persistent author containers with a local web UI. Harbor owns reference solutions, nop baselines, solver trials, MCP, simulated users and separate verifier environments. TrajEvo coordinates production targets, contamination checks, evidence and exports.

## Setup

Requirements: Python 3.11+, uv, Node.js, the host Claude Code or Codex CLI selected by `roles.analysis.harness`, and a Linux Docker engine. npm is needed when installing Paseo. Docker Desktop works on Windows; Harbor runs on the host.

```bash
uv tool install harbor==0.25.0
uv tool install .
cp configs/local.example.yaml configs/local.yaml
```

Set the endpoint and direct API key in `configs/local.yaml`, then build the reusable images:

```bash
trajevo setup --config configs/local.yaml
```

The default model is `deepseek-v4.1-flash-1017`. Each role can select its own model, endpoint and key. Analysis, author and solver roles support Claude Code or Codex. The simulated user defaults to Harbor's host-side Terminus 2 loop with ACP. RewardKit judges normally call the model directly; `roles.judge.options.judge` overrides the judge type.

Install the Paseo CLI first, for example with `npm install -g @getpaseo/cli`. `setup` checks the installed CLI, builds images and pulls `python:3.13-slim`, which `harbor check` reviews run in. Set `paseo.command` to an executable argv and `paseo.home` to select a host daemon when needed. Host analysis reuses that daemon, starts it only if stopped, and passes gateway settings per agent. Existing daemons are never restarted or stopped. Images preinstall pinned CLI versions, acpx, RewardKit and basic tools; the author image also includes Paseo, Harbor and skills. Tasks must build from `harbor.approved_images`; extend that list for your own bases. Initial setup needs network access. See [configuration](configs/README.md).

## Web dashboard

```bash
trajevo web
```

The browser opens `http://127.0.0.1:8787`. Choose New production, enter a prompt, complete-trajectory target, output directory and configuration file, then start.
View progress, verifier results, feedback, output files and live logs in the same dashboard. The sessions tab displays host analysis activity directly and automatically connects container authors to their native Paseo page, without entering a host, port or password.
Models, keys and advanced settings come from the selected YAML configuration. Relative paths resolve from the displayed server working directory.

Runs under the working directory's `runs/` folder are discovered automatically. Attach other output directories from the sidebar. Continue prepared feedback with a target, resume existing production or stop it.
Workers continue when the browser or dashboard server closes; use Stop to end production. The server binds to localhost. Use `trajevo web --port 8788 --no-open` to change the port and skip browser launch.

## Produce data from the CLI

```bash
trajevo data --config configs/local.yaml --prompt "datasets/" --target 16 --out runs/demo
```

The prompt accepts a path, URL, business request or a mixture. Host analysis reads local files directly. Selected business files and feedback are handed to the relevant author workspace; original reference tasks, answers and the source-check corpus remain on the host. **All relative input paths resolve from the command's working directory.** Only `--out` sets the output directory.

`--target 16` requests 16 complete, strictly passed, clean and distinct solver trajectories. A trajectory may yield multiple SFT records, reported separately. Scenario counts are soft expectations. Exhausting the budget preserves partial results and returns exit code 1.

Analysis, author turns, host Harbor commands and overall production have no wall-clock limit by default. Set optional limits in seconds or stop explicitly. Native task verifier and environment build limits still apply; see [configuration](configs/README.md).

To inspect feedback before production:

```bash
trajevo feedback --config configs/local.yaml --prompt "Design original inventory reconciliation tasks using datasets/" --out runs/demo
trajevo data --config configs/local.yaml --target 16 --out runs/demo
trajevo status --out runs/demo
trajevo resume --config configs/local.yaml --out runs/demo
trajevo stop --out runs/demo
```

One output directory is one production run. Resume explicitly; completed evidence is reused. Use a new output directory for changed prompts or execution configuration. Endpoint keys and time limits may change when resuming in place. Ambiguous unfinished paid trials stop for inspection rather than silently purchasing another attempt.
Invalid packages do not consume the submission budget. Source-check rejections and graded revisions consume one slot. Infrastructure errors are unscored, do not consume a slot, and pause production; resume the same revision with existing Harbor evidence. Concurrent identical revisions share one evaluation, and cached results remain available at the budget limit.

`status` lists Paseo URLs, session IDs and host workspaces. The host daemon belongs to the user; container passwords are in `private/*-connection.json`. Inspect host activity and automatically connected container sessions in the dashboard, and files in `work/<scene>/`. Services remain available after completion. `stop` cancels this run's analysis agent and removes its owned containers, preserving files and the shared host daemon. Opening a container's raw Paseo URL still permits manual Direct connection.

## Results

```text
runs/demo/
  run.json                 state, public configuration, submissions, image identities
  feedback.md              exploratory findings organized by business scenario
  references/              source scope and original-task texts when applicable
  work/analysis/           host analysis workspace, prepared.json and staged materials/
  work/<scene>/            request.json, persistent author files, tasks, submission reports, solver transcripts
  tasks/<revision>/        immutable task source, environment and initial materials
  evaluations/<revision>/  native Harbor review, jobs/trials, verifier output, artifacts, ATIF
  reports/usage.json       raw provider usage, calls and timing by role
  private/                 credentials, session homes, raw model recordings; do not publish
  export/                  tasks, trajectories.jsonl, sft.jsonl, rollouts.jsonl, summary.json
```

Each submission first passes `harbor lint` (findings make it invalid without using budget) and a `harbor check` rubric review (failure rejects the revision before any paid trial). The oracle must pass, nop must fail strict completion, and at least one real solver attempt must pass. Every graded solver rollout is written, redacted, to the author's `.trajevo/rollouts/` and linked from the report so revisions follow real failures. Partial credit is diagnostic. Judge, infrastructure and collection failures are ungraded. Export additionally requires complete recorded model context, including system messages and tools, and rejects contamination, credentials, unsupported context, excessive length and duplicates. ATIF is retained as execution evidence; training context comes from the recording gateway.

Programmatic checks, RewardKit rubrics and combinations are supported. Task source preserves reproducible environments and initial materials. Declare native artifacts/collect to save final state; containers are not archives. Time and token usage are measured per run. Monetary cost remains `null` when endpoint pricing is unknown.

```bash
trajevo evaluate --config configs/local.yaml --task examples/tasks/order-audit --target 1 --out runs/check
trajevo export --config configs/local.yaml --out runs/check
```

MCP, simulated-user and rubric behavior depends on the task and provider. See [environments](docs/environments.md), [feedback](docs/feedback.md), and [layout and recovery](docs/repository-layout.md).

## Development

```bash
uv sync --extra dev
uv run python -m pytest -q
```

Versioned upstream skills and licenses ship inside the Python package. Running from a clean checkout does not depend on `.scratch` or predownloaded datasets.
