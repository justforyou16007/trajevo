# Changelog

## [1.3.0] - 2026-11-03
### Features
- `trajevo` opens a desk: one Claude Code agent in the operator's host Paseo that they simply talk to. It clarifies the request, starts an analysis, shows the scene plan, starts production once the operator agrees, relays author questions and explains results.
- The desk acts only through `trajevo mcp`, a stdio MCP server: runs, run_status, scene_plan, read_file, events, request_analysis, start_production, continue_run, rewind_scene, fork_run, evaluate_task, stop_run and message_author. Tools validate every state transition, launch `trajevo start` detached and redact all output.
- Paid tools are confirmed by the operator: the desk runs in Claude Code's default permission mode with those tools under `ask`, while shell, file editing and web access are denied.
- The host watches runs and, while the desk is idle, tells it about new events (analysis finished, task accepted or rejected, author question, run ended); `events` returns each one once.
- The `trajevo-desk` skill holds the judgement: what to ask, how to present a plan, how to read results and what to suggest next.
- New `roles.desk` (Claude Code only); it is not part of a run's configuration identity.
### Design Rationale
- Deterministic operations are tools whose server enforces the rules, and free judgement lives in skills. The model decides what to do; code decides what counts and what is allowed, and a human click approves spending.
- Runs keep their engine: every tool goes through `trajevo start`/`stop`, so budgets, evidence reuse, interruption recovery and cleanup are unchanged.
- MCP over stdio is spawned by the agent harness itself, so the tools work whenever the desk session runs.
- The code is grouped by responsibility into `core`, `agents`, `production`, `evaluation`, `data` and `interfaces`; protocol normalization moved out of `trajectory.py` into `data/records.py`, and credential collection and redaction live once in `core/secrets.py`.
### Removed
- Dashboard write actions (new run, attach, continue, stop, rewind, fork, operator messages, settings) and their dialogs: `trajevo web` is a read-only progress page.
- `trajevo status`, `trajevo export` and `trajevo evaluate` (use `run_status`, the automatic export, and `evaluate_task`).
### Notes & Caveats
- Closing `trajevo` (Ctrl+C) stops the desk's gateway; runs continue. Run `trajevo` again before chatting with the desk in the Paseo app; it delivers the events from while it was closed.
- Run files `private/web.json` and `private/web-console.log` are now `private/launch.json` and `private/console.log`.
- The desk's permission rules live in the user settings of its private Claude home: Claude Code 2.1 drops a project's allow rules until the workspace is trusted, which would make every free tool ask too. Deny rules close the built-in tools (shell, files, web, subagents) and `disableBypassPermissionsMode` keeps the session from skipping prompts.
- The desk session runs under a private home, so `trajevo` records the operator's home and Paseo paths in `.trajevo/desk/operator-env.json`; runs launched by the tools use them and reach the operator's Paseo daemon instead of trying to start another one.
- Paseo 0.11 opens a conversation by workspace; the link is built from the daemon's agent record and falls back to the Paseo home page.

## [1.2.0] - 2026-11-03
### Features
- Drive production as a conversation: each agent keeps one Paseo session and an append-only host thread (`threads/<actor>.jsonl`) of briefs, evaluation reports, operator messages, check-ins, validation errors and a completion notice. Pending messages are merged, redacted and delivered only while the agent is idle (`paseo send --prompt-file`).
- Host-owned outbox `<run>/outbox/<actor>/` holds message files, full reports, solver transcripts and `facts.json`; container authors see it read-only at `/workspace/.trajevo/host`, so an author cannot rewrite the evidence it is shown.
- `trajevo-task` returns immediately; reports arrive as messages. Authors declare `--status done|blocked|working`, which stops or resumes check-ins; `blocked --note` is how an author asks the operator a question (the dashboard shows it and the operator replies in the thread).
- Author notes: `trajevo-notes problem|idea|lesson|show` keeps an append-only judgement log with generated `notes.md` and a ≤2000-character pack appended to every host message, combining host-owned results with the author's open problems, rejected ideas and lessons (and other scenes' lessons as data).
- Standing roles are written to each workspace's `CLAUDE.md`/`AGENTS.md`, which Claude Code and Codex reload every turn.
- Analysis output that fails validation is sent back to the same session up to `budget.analysis_retries` times.
- Terminal-output tasks need no output file: the author-task skill ships `terminal_output.py` and a `[[verifier.collect]]` hook that hands the solver's ATIF trajectory (or the reference's `oracle.txt`) to the separate verifier.
- Reports state why a stage was not graded (grader exception, `reward-details.json` error, verifier problem).
- One lifecycle command: `trajevo start` creates, continues (with explicit infrastructure retry), analyses only (no `--target`), rewinds one scene (`--rewind-scene [--reset-workspace]`) or reuses another run's analysis (`--fork-from`). The dashboard adds per-agent message threads with a send box, scene rewind and analysis reuse.
### Design Rationale
- The previous loop sent a fixed "Continue" prompt whenever an author went idle and counted it as a turn, while authors blocked on report waits that their harness killed after minutes. Event-driven messages make every continuation carry new information and remove the waits entirely.
- Memory is an append-only event log rendered into pages and a short deterministic pack; the host supplies results and the agent records only judgement, so a compacted or replaced session continues from facts it cannot misstate.
- Scene rewind replaces a session but keeps content-addressed submissions and Harbor evidence, so nothing paid is repeated; configuration changes reuse analysis through a new run instead of mutating an existing one.
- The `harbor check` reviewer no longer stops at the 30 minutes in Harbor's check template; `harbor.timeout_s` remains the optional deadline. A slow judge reviewing a complex checker hit that cap and paused production as an infrastructure error.
- Interrupting TrajEvo no longer kills paid Harbor work: Harbor runs detached, writing to its log file, so a second Ctrl+C leaves it running and the next `start` waits for it and collects the result. `stop` is the hard stop that ends it, removes the Harbor trial containers, networks and built images it leaves, and marks the revision unscored. A trial whose executor died is retried only when the operator continues the run; it used to stay stuck as an infrastructure error forever.
- Runs remove their containers and network when they end, because leftovers exhaust Docker's address pool; everything needed to continue is on host mounts.
### Removed
- `trajevo feedback`, `data` and `resume` (use `start`), the blocking wait in `trajevo-task`, and `budget.author_sessions` (replaced by `budget.author_nudges`, which counts consecutive unproductive check-ins and resets on each submission).
### Notes & Caveats
- `run.json` schema is now 3 and the author image is `trajevo-author:0.15.0`: run `trajevo setup`; 1.1 output directories cannot be continued.
- The native Paseo page is unavailable after a run ends; threads, notes, reports and transcripts remain. Only `waiting_permission` keeps its containers, and a hard-killed process cleans up on its next `start`.
- The terminal-output recipe prefers command output and falls back to agent replies, because replies often wrap or summarise a correct answer; it does not cover simulated-user runs, and a solver whose logs cannot be collected scores 0 rather than an infrastructure error.
- Background evaluations are found through their pid files; on Windows each records its process creation time, so a reused pid is never waited on or killed. A hard stop that cannot end a process reports it and keeps tracking it. Every paid launch, including resumes, infrastructure retries and regrades, honours a requested stop, and `harbor.retries` bounds regrades across restarts rather than per restart. `harbor.timeout_s` still terminates a detached evaluation at its deadline.
- A message whose delivery outcome is uncertain counts as delivered; a just-messaged agent has 30 seconds to start its turn before it counts as idle.
- When production ends, the completion notice is queued in every author thread but no extra paid turn is started; it is delivered only if the run is continued. Running authors are stopped as before.
- An author waiting on a permission prompt (for example `AskUserQuestion`) no longer ends the run while other evaluations are in flight; the run ends as `waiting_permission` only once nothing else can progress. The author role forbids `AskUserQuestion` and points to `--status blocked`.
- A `reward-details.json` with an `error` key marks a grader failure and makes that stage ungraded; tasks must use other keys for ordinary details.
- If the author's notes cannot be rendered, messages fall back to a facts-only pack instead of stalling delivery. Empty private values are ignored during redaction.
- `--reset-workspace` archives the workspace and discards that scene's queued-but-undelivered requests; submissions already recorded are kept.
- Messages typed directly into the native Paseo page bypass the host thread and are not recorded there.

## [1.1.0] - 2026-11-02
### Features
- Run `harbor lint` (default rules, `harbor.lint_ignore`) on every submitted revision; findings make the package invalid without using submission budget.
- Review each revision with `harbor check` before any paid trial, using the judge role through the gateway (`harbor.review`, `review_rubric`, `review_ignore`); a failed review rejects the revision and reports each failed criterion to the author.
- Write every graded solver rollout, redacted, to the author workspace (`.trajevo/rollouts/<revision>/solver-NNN.md`) and link it from the report; author prompts ask for revisions that follow the real failure.
- Return 409 instead of 400 when a dashboard launch races another launch of the same run.
- Run analysis as an isolated native Paseo session on the host through the public Paseo CLI and the user's existing daemon; read local input paths directly and allow feedback recovery without Harbor preflight or a production target.
- Explicitly hand selected business materials and feedback to persistent author workspaces, while keeping reference originals private; preserve authored edits across resumes.
- Default analysis, author, host Harbor command and overall production time limits to unlimited; allow changing time limits when resuming an existing run.
- Add a localhost web dashboard for creating, resuming and stopping production, inspecting progress, artifacts and logs, and viewing Paseo sessions; it connects to container authors automatically, keeps connection passwords out of URLs and run metadata, and production workers outlive it.
### Design Rationale
- AutoEnvScaling (arXiv 2610.14163) reports that removing solver rollouts from the task author's workspace erases most of the curriculum gain, and uses Harbor's task review to catch errors shared by reference solutions and tests that oracle/nop checks cannot see.
- Harbor already enforces task layout, separate verifiers, privileged/capability Compose settings and escaping or writable binds; those hand-written rules were removed. TrajEvo keeps only its own policy: reference solution, approved images, host paths/devices/namespaces, external volumes/configs/secrets, interpolation and build contexts (coverage verified against Harbor 0.25).
- Unscored reviews follow the trial rules: reuse completed evidence, never repurchase implicitly, retry only on explicit resume after the previous executor has ended, and keep the previous evidence; unreadable reports count as unscored.
- The review agent runs in the prebuilt `trajevo-runtime:24.04` through a Compose overlay, so Harbor's installer finds the pinned Claude Code instead of installing Node and the harness over the network for every review.
- Transcripts are published into a workspace the author controls: link-containing folders are refused and the file is replaced atomically, never written through an author-planted link. Publication failures are reported beside the verdict instead of hiding it.
- `harbor.lint_ignore` cannot skip the lint rules that replaced TrajEvo's own isolation checks.
### Removed
- Old executor constants, unused leakage/file helpers (`index_for`, `screen_materials`, `find_named`, `unparsed_pattern`) and the unreachable host branch of the author connection.
- Compatibility with runs that used a managed private Paseo daemon, the no-op Paseo context manager and the SDK-shaped `poll()` result.
### Notes & Caveats
- `run.json` schema is now 2: output directories from 1.0 cannot be resumed and are hidden from the dashboard; start a new `--out`.
- Lint is stricter than the removed rules: writable relative bind mounts are rejected.
- Reviews are paid agent runs in Harbor's `python:3.13-slim` check container, which `trajevo setup` now pulls up front; disable with `harbor.review: false`. Judge models whose names contain a provider prefix may need a Claude Code compatible endpoint.

## 1.0.0

- Replace custom execution, session services and CLI argument templates with Paseo author sessions and native Harbor 0.25 jobs, ACP, MCP and separate verifiers.
- Ship reusable author/runtime/gateway images and versioned skills in the Python package.
- Replace legacy configuration with local.example.yaml; keep output directories and complete-trajectory targets in CLI arguments.
- Preserve immutable task sources, native trial artifacts and full model context; require oracle pass, nop failure and a strict solver pass before training export.
- Report complete trajectories separately from SFT segments; preserve raw per-role usage and unknown monetary cost explicitly.
- Support native regrade without solving again, explicit recovery of definite infrastructure failures, and reuse completed evidence.
- Rewrite Chinese/English READMEs and operational documentation for the new architecture. Old code and configuration are not compatible.

## Pre-1.0 development history

- Let one feedback agent interpret free --prompt requests containing business goals, paths and URLs; remove input-type flags and implicit prompt reuse.
- Permit business-only production with explicitly recorded reference-check scope; preserve strict errors for missing or changed declared corpora.
- Default to one solver attempt with no difficulty window; require a valid reference and a successful solver trajectory, with optional pass-rate bounds.
- Let agents propose scenario distributions, choose mixed task types and use configured approved images; remove table-driven type gates and bootstrap instructions.
- Remove obsolete results_dir/runtime/bootstrap configuration and old input flags without migration; previous output directories require fresh preparation.

- Select one output directory with CLI --out, containing feedback, reference texts, logs, scenarios and exports; remove output paths from YAML and validate both input artifacts before publication.

- Build backend and Claude Code arguments in code; prepare MCP only for tasks with servers and resume only existing sessions.
- Divide the SFT goal into soft scenario expectations, report retained counts and gaps, and balance capped exports across scenarios.

- Configure independent endpoint api_key values directly in the local execution config; keep credentials masked in model representations and out of agent settings.
- Document the public CLI pipeline from a fresh checkout with explicit terminal credential setup.
- Retain feedback generation timing/cost under feedback_run when data continues through task export.

- Remove batch iteration IDs: one output directory holds one job, with explicit --resume and no iteration metadata.

- Resolve configured host paths from the invocation directory, retaining that base in execution workers.
- Use input-defined benchmark scope and configurable provenance labels instead of built-in dataset names.
- Set the default model to deepseek-v4.1-flash-1017; document all main configuration fields.
- Add a global target for qualifying SFT records, progress reporting, budget shortfalls and bounded export.
- Keep default.yaml directly usable and exec.example.yaml as the local execution configuration template.
- Replace development plans and machine-specific trial reports with maintained user documentation.

## 0.9.0

- Organize feedback by business scenarios in one exploratory session; keep delivery hints optional.
- Author native Harbor tasks through pinned create-task and rewardkit skills.
- Share the authored verifier across oracle, diagnostic untouched baseline, solvers and exported tasks.
- Prebuild approved shared runtime images and reuse isolated execution infrastructure.
- Retain task snapshots and clean training trajectories; remove the legacy generation pipeline.
- Provide Chinese and English project READMEs.
