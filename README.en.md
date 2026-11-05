# TrajEvo

[中文](README.md)

Turn free-form requests, local paths or URLs into new agent tasks, verify them in real containers, and export training trajectories. Inputs are not tied to a particular benchmark.

You talk to a desk agent in the `trajevo-desk` project of your host Paseo; Paseo also manages host analysis and persistent author containers. Harbor owns reference solutions, nop baselines, solver trials, MCP, simulated users and separate verifier environments. TrajEvo coordinates production targets, contamination checks, evidence and exports.

## Setup

Requirements: Python 3.11+, uv, Node.js, the host Claude Code CLI (used by the desk) plus the CLI selected by `roles.analysis.harness`, and a Linux Docker engine. npm is needed when installing Paseo. Docker Desktop works on Windows; Harbor runs on the host.

```bash
uv tool install harbor==0.25.0
uv tool install .
cp configs/local.example.yaml configs/local.yaml
```

Set the endpoint and direct API key in `configs/local.yaml`, then run once in the project directory:

```bash
trajevo setup
```

It builds the reusable images and prepares the desk in your host Paseo:
- the desk directory `desk.home` (default `~/.trajevo/desk`, which must be outside any git repository);
- the desk's own model gateway, which keeps running across reboots;
- a provider named "TrajEvo" in Paseo's `config.json` (the previous file is kept as `config.json.bak`, everything else stays as it is, and `paseo reload` loads it without restarting the daemon);
- the `trajevo-desk` project and a first workspace;
- a trust entry for the desk directory in `~/.claude.json` (this one entry only); without it Claude Code ignores the directory's allow rules.

Running it again is safe. One desk serves one project, and one Paseo has one desk.

| Changed | Takes effect |
| --- | --- |
| `roles.desk`, `endpoints` (the desk's model, address, key) | No setup: the next new desk conversation restarts the gateway |
| Run settings (`budget`, `harbor`, other roles' models) | No setup: new runs use them; existing runs refuse a changed configuration, so `fork_run` |
| `desk.home`, `desk.title`, `paseo.command/home`, or a TrajEvo upgrade | Run setup again |

The default model is `deepseek-v4.1-flash-1017`. Each role can select its own model, endpoint and key. Analysis, author and solver roles support Claude Code or Codex. The simulated user defaults to Harbor's host-side Terminus 2 loop with ACP. RewardKit judges normally call the model directly; `roles.judge.options.judge` overrides the judge type.

Install the Paseo CLI first, for example with `npm install -g @getpaseo/cli`. `setup` also checks the installed CLI and pulls `python:3.13-slim`, which `harbor check` reviews run in. Set `paseo.command` to an executable argv and `paseo.home` to select a host daemon when needed. Host analysis reuses that daemon, starts it only if stopped, and passes gateway settings per agent. Existing daemons are never restarted or stopped. Images preinstall pinned CLI versions, acpx, RewardKit and basic tools; the author image also includes Paseo, Harbor and skills. Tasks must build from `harbor.approved_images`; extend that list for your own bases. Initial setup needs network access. See [configuration](configs/README.md).

## Start: talk to the desk

Open Paseo, go to the `trajevo-desk` project and start a conversation in a workspace (`trajevo` prints and opens the first workspace). The "TrajEvo" and Claude providers behave the same: model and permissions follow the configuration, and with Claude the composer may show a Claude model name while the gateway serves `roles.desk.model`. No process needs to stay open in a terminal. From then on you only talk:

1. Describe what you need (business goals, local paths, links, constraints). The desk asks what is missing, then **only analyses** in the background.
2. The analysis session appears in the same project as `<run> · 分析`; open it to watch. It reads only the inputs the request names and reports findings only: a fixed-section `feedback.md` (scope, structure, distribution, interaction and grading, capabilities, failure evidence, cautions), the inputs it read and the private reference texts; no scenes, materials or counts.
   The desk then reviews it (scope, sections, evidence; `revise_analysis` sends it back) and decides the scenes with you: what each is about, its form (final answer, terminal output, files, service state, simulated user), its count and the sources its author may collect from (`plan_scenes`), shows you the plan and asks before starting.
3. Once you agree in the conversation it starts production, with no permission prompt. Revisions and retries then proceed automatically within the budget.
4. Accepted or rejected tasks, author questions and the end of a run are sent by the run's own background process to the conversation that started it. The desk relays author questions and passes your answers back.
5. Stop, continue, rewind a scene, reuse an analysis with another configuration, or evaluate an existing task: just say so.

The desk can only use the tools of `trajevo mcp`: it has no shell, cannot edit files and cannot read the keys in your configuration. Deterministic work (state checks, launching, stopping, budgets, no repeated purchases, redaction) is enforced by those tools; clarifying requests, explaining plans and interpreting results live in its skill. None of its tools shows a permission prompt, and they are all it can use (built-in commands, file and web tools are denied), so the desk always uses Claude Code. Production starts only with the plan you were shown (`plan_sha256`), and `budget` bounds what it spends. Host analysis and authors also run without prompts; only what Claude Code itself still asks about waits for you (the run becomes `waiting_permission`).
The desk calls its model through its own gateway: after changing `roles.desk.model`, the next new conversation uses it (starting its tools restarts the gateway with the new configuration); `trajevo setup` applies it at once.

For a new need, open a new workspace in `trajevo-desk`: each workspace is a separate conversation, and a run reports to the conversation that started it. All desk conversations and analyses share the project's analysis knowledge base (`.trajevo/wiki/`): analyses record the sources they read, task directions, problems and lessons, and the host adds every run's results; the desk reads it (`wiki` tool) before planning a request, so it builds on other conversations' analyses. It holds findings only, never your decisions such as counts or budgets, and authors never see it; they keep their own notes. The desk asks before acting on a run another conversation started. At most `paseo.max_runs` runs produce at once (default 1): the author and Harbor limits are per run, and the machine is shared.
Notices missed while a conversation was closed are not lost: events are kept in each run's `events.jsonl`, and the desk fetches them when you come back.

`trajevo web` opens a read-only progress page: runs, verifier results, file previews, message threads and live author container sessions (logged in automatically). Every action happens in the desk conversation.

## Command line (advanced)

The desk's tools run `trajevo start` in the background; you can also run it directly:

```bash
trajevo start --prompt "Design original inventory reconciliation tasks using datasets/" --out runs/demo  # no --target: analysis only
trajevo start --target 16 --out runs/demo     # give the analysed run a target
trajevo start --out runs/demo                 # continue after an exit or infrastructure error
trajevo start --out runs/demo --rewind-scene s1 [--reset-workspace]
trajevo start --config configs/other.yaml --fork-from runs/demo --target 8 --out runs/demo-b
trajevo stop --out runs/demo
```

`--config` defaults to `configs/local.yaml`. The prompt accepts a path, URL, business request or a mixture. Host analysis reads local files directly. Selected business files and feedback are handed to the relevant author workspace; original reference tasks, answers and the source-check corpus remain on the host. Relative input paths resolve from the working directory the run was created in (the project directory for runs the desk creates).

`--target 16` requests 16 complete, strictly passed, clean and distinct solver trajectories. A trajectory may yield multiple SFT records, reported separately. Scenario counts are soft expectations. Exhausting the budget preserves partial results.

Analysis, author turns, host Harbor commands and overall production have no wall-clock limit by default. Set optional limits in seconds or stop explicitly. Native task verifier and environment build limits still apply; see [configuration](configs/README.md).

After start, production is a conversation with the agents. The host validates the analysis output and sends errors back into the same session. Each scene's author keeps one session: `trajevo-task` returns at once and the evaluation report (review verdict, solver transcript paths and the author's notes pack) arrives as the next message. The host checks in only on an idle author with nothing pending, at most `budget.author_nudges` times; authors declare `trajevo-task --status done|blocked`. Authors record problems, ideas and lessons with `trajevo-notes`, which survive context compaction. When a model call fails for good (for example the upstream refuses a request), Claude Code or Codex ends the turn, which looks like the agent finishing. The host recognises this from the gateway records and asks the agent to continue; this does not count against the analysis's fix attempts or an author's check-ins. Refusals that depend on which route a relay picked ("must be passed back" 400s) are first sent again by the gateway, up to 3 times, unnoticed by the agent. After 3 such interruptions in a row the host stops resuming that agent (the analysis then fails; continuing the run tries again).

One output directory is one production run. Continuing reuses completed evidence and delivers undelivered messages once the agent is idle. Use a new output directory (or `--fork-from`) for changed prompts or execution configuration. Endpoint keys and time limits may change in place. Ambiguous unfinished paid trials stop for inspection rather than silently purchasing another attempt; a message whose delivery is uncertain counts as delivered and is never sent twice.
Invalid packages do not consume the submission budget. Source-check rejections and graded revisions consume one slot. Infrastructure errors are unscored, do not consume a slot, and pause production; the next `start` retries the same revision with existing Harbor evidence. Concurrent identical revisions share one evaluation, and cached results remain available at the budget limit.

The host daemon belongs to the user; container passwords are in `private/*-connection.json`. Inspect container sessions in the read-only dashboard, and files in `work/<scene>/`. When a run ends (including on errors and interruption) its author containers are stopped, not removed, and continuing starts the same containers and sessions again; its gateway and the containers, networks and images Harbor's trials left are removed. Nothing is touched while an author waits for an answer (`waiting_permission`). Base images and the desk's long-running gateway are kept. Files and the shared host daemon are untouched, and threads, notes and reports stay readable. `stop` also cancels this run's analysis agent. Stopped author containers of runs you no longer need can be removed with `docker rm` by their `trajevo.run` label. Opening a container's raw Paseo URL still permits manual Direct connection.

One Ctrl+C stops new evaluations and waits for running ones; a second exits TrajEvo while paid Harbor evaluations finish in the background with the model gateway kept for them. `start` then collects their results without buying them again; `stop` ends them at once and removes the trial containers Harbor left, and the interrupted revision uses no submission budget and is retried when the run continues.

## Results

```text
runs/demo/
  run.json                 state, public configuration, submissions, image identities
  threads/                 each agent's message thread (briefs, reports, check-ins, your messages) with delivery state
  events.jsonl             events sent to the desk conversation (analysis finished, task results, author questions, run ended)
  outbox/<agent>/          host-written inbox, reports, solver transcripts and facts.json (read-only .trajevo/host/ for authors)
  feedback.md              exploratory findings organized by business scenario
  references/              source scope and original-task texts when applicable
  work/<run>-analysis/     host analysis workspace, prepared.json and staged materials/
  work/<scene>/            CLAUDE.md/AGENTS.md role, request.json, author files, notes/, tasks and submission requests
  tasks/<revision>/        immutable task source, environment and initial materials
  evaluations/<revision>/  native Harbor review, jobs/trials, verifier output, artifacts, ATIF
  reports/usage.json       raw provider usage, calls and timing by role
  private/                 credentials, session homes, raw model recordings; do not publish
  export/                  tasks, trajectories.jsonl, sft.jsonl, rollouts.jsonl, summary.json
```

Each submission first passes `harbor lint` (findings make it invalid without using budget) and a `harbor check` rubric review (failure rejects the revision before any paid trial). The oracle must pass, nop must fail strict completion, and at least one real solver attempt must pass. Every graded solver rollout is written, redacted, to the author's read-only `.trajevo/host/rollouts/` (`outbox/` on the host) and linked from the report so revisions follow real failures. Partial credit is diagnostic. Judge, infrastructure and collection failures are ungraded. Export additionally requires complete recorded model context, including system messages and tools, and rejects contamination, credentials, unsupported context, excessive length and duplicates. ATIF is retained as execution evidence; training context comes from the recording gateway.

Programmatic checks, RewardKit rubrics and combinations are supported. Task source preserves reproducible environments and initial materials. Declare native artifacts/collect to save final state; containers are not archives. Time and token usage are measured per run. Monetary cost remains `null` when endpoint pricing is unknown.

To evaluate an existing Harbor task, tell the desk the task directory and target (for example "evaluate examples/tasks/order-audit, 1 trajectory"); it calls `evaluate_task`. Exports refresh after every evaluation.

MCP, simulated-user and rubric behavior depends on the task and provider. See [environments](docs/environments.md), [feedback](docs/feedback.md), and [layout and recovery](docs/repository-layout.md).

## Development

```bash
uv sync --extra dev
uv run python -m pytest -q
```

Versioned upstream skills and licenses ship inside the Python package. Running from a clean checkout does not depend on `.scratch` or predownloaded datasets.
