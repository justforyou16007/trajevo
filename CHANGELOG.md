# Changelog

## Versioning

TrajEvo is numbered from 1.0.0. The versions before it (0.6 – 2.10.1) were test versions; their notes
are in [docs/history/changelog-test.md](docs/history/changelog-test.md) and their numbers mean
nothing here.

- **Major**: the run format or the library format changes: data made before (a run's directory, the
  library's tasks and environments) can no longer be used as it is.
- **Minor**: new features, commands or export files, and settings added, removed or renamed. Every
  configuration edit a release needs is listed under its Notes & Caveats.
- **Patch**: fixes, skill and prompt changes, documentation, refactoring, small page changes.

The run format (`RUN_FORMAT`, `format` in `run.json`) and the library format (`LIBRARY_FORMAT`, in
each library item's `item.json`) are numbered on their own, and every release names both
([docs/internals.md](docs/internals.md), section 14). The library format covers everything a library
task needs to be evaluated and rolled out again as it is: the task package, its environment and how
the runner starts it, the `trajevo_verify` interface and the judge's environment. A change that
raises neither must keep the data usable: new fields and files may be missing, new settings have
defaults (filled in when a run's recorded configuration is compared), and a test shows an earlier
run continuing. A run whose configuration uses a setting a release removed is not promised to
continue; finish it on the version it started with. Before a release, a sample of library tasks
(one per source version and world) replays its reference under the new code.

Changes gather under `[Unreleased]`; a release is one `Release X.Y.Z` commit, tagged `vX.Y.Z`.

## [Unreleased]

## [1.1.1] - 2026-12-02
Run format 1, library format 1.

### Refactors & Cleanup
- **Unified lifecycle status constants.** Consolidated duplicated `RUN_ENDED`, `ASSIGNMENT_LIVE`,
  `ASSIGNMENT_ENDED`, and `SUBMISSION_FINAL` vocabularies in `core/state.py` and imported them from
  `assignments`, `archive`, `notify`, `submit`, and `reuse`.
- **Shared planning & frozen-workspace helpers.** Deduplicated `derive`/`salvage` workspace staging
  into `_prepare_frozen_workspace()`, shared `run_capacity()` and `derivable_parents()` between
  `plan_next()` and live-session reuse (`supervisor.can_continue_session()`), and extracted
  `_direction_state()` with per-call direction grouping.
- **Cleaner module boundaries.** Split assignment page rendering and direction text/coverage helpers
  into `production/briefing.py` (re-exported from `assignments.py` for compatibility) and split
  streaming model usage accounting into `data/usage.py` (re-exported from `export.py`).
- **Explicit cache sharing & lighter dashboard polling.** Added an explicit `texts_cache` parameter
  to `Store` so `interfaces/web.py` no longer reaches into `store._texts`, split revision/node
  serialization into helpers, and skipped building unused revision/node payloads on overview polls.
- **Smaller quick wins.** Consolidated Windows `GlobalMemoryStatusEx` probing into
  `core/process._win_memory_status()`, extracted `submit_command()` and `producer_command()` out of
  `cli.dispatch()`, updated `assignments.py`'s module docstring, and formatted `resources/web/style.css`
  into readable multi-line blocks with identical rules.

## [1.1.0] - 2026-12-01
Run format 1, library format 1.

### Features
- **One model, no teacher and no student.** The run's model is `roles.solver`: its tries are the
  data, and the share of them that passed is how hard a task is. It tries every task
  `harness.attempts` (or `harbor.attempts`) times, the tries at once, as many as the trial places
  allow, and every try that passes is exported as a record of its own (`meta.attempt`). New settings
  `difficulty.max_pass_rate` (SFT: a task the model passes more often does not count, stays a parent,
  is exported marked `counted: false`, and its producer is asked for a harder one; none by default)
  and `difficulty.rl_pass_rates` (RL: the band a task's pass rate must fall in). Every record carries
  `meta.pass_rate`; reports, the run report, `trajevo status` and the progress page give the model's
  passes of tries. The page lists each try of a revision (passed or its score, tool calls, replies,
  reasoning length, a link to its transcript) beside the reference's tool calls, and marks a reused
  library task, which has no producer session, as such.
- **What the exported data is made of.** `summary.json` has a `profile`: where the records come
  from (tasks and records by origin: reused, built, derived; environment versions made here or taken
  from the library; directions by the world they start from), and the spread of tool calls, replies,
  simulated user turns, reasoning per reply, context tokens and the model's tool calls over the
  reference's, each with its median, mean, p90 and bins. The progress page shows it in a panel of
  its own with a histogram for each; `trajevo status` gives the medians. Every record's
  `meta.tokens` is what the rollout model's service counted (`context`: the largest context a call
  reached; `output` and `reasoning`: what it wrote), read from the recording. `export.tokenizer` is
  gone: the rollout already keeps within the model's own context, counted by its service.
- **A record is made once, when its try is judged.** The evaluation that checks a passing try
  (credentials, source labels, the recording) keeps its training record beside the verdict
  (`solver-NNN.record.json`); the export trusts it and only assembles the files. A try judged before
  1.1.0 has its record made by the next export, once. Exporting a run no longer grows with the
  number of gateway tokens it has issued.
- **Checks are made once, where the thing is made.** Credentials are found in one pass over a text
  (the gateway's keys by their form, then looked up), so handing a task in, judging a try and
  redacting the progress page no longer take longer as a run issues keys (a hand-in had come to six
  minutes at 10,000 keys). Counting progress (status, the progress page, the periodic export, the
  sibling check) checks the ledger's chain; each use of a kept verdict checks that file, and the
  final export checks every file. The supervisor writes the export again only when the ledger, the
  plan or the export settings changed (and every 30 minutes all the same); the manifest hashes the
  data files as they are written and keeps the hashes of copied tasks and environments. A reused
  task is handed in by a process of its own, so the supervisor's round no longer waits for it.
  A process builds the originals' index and checks their corpus once (again only when a file
  changes), and choosing a parent reads the round's submissions instead of one file per hop:
  `trajevo status` went from over a minute to seconds. The progress page's overview no longer carries
  the task tree (the tasks tab loads it), so it answers in about a second. The final export also
  checks each training record against the digest its verdict holds, and leaves out the rollouts of
  tries whose verdict is not in the ledger.
- **A model service down is not the sessions' fault.** When most running sessions' model calls fail
  at once, those that fail again wait for the service with their places freed, no new assignment
  starts, one is tried again every 10 minutes and they go on, with the time they waited given back,
  once it answers; after 4 hours they are cancelled as before. The desk hears when it begins and ends.
- **A derive page to read again.** Sessions read `assignment.md` five or six times, once after
  every compaction. The page now shows the files that make the parent task and the shape of its data
  files (in the workspace's copy), the tools of its world by name (their arguments in
  `parent/tools.md`), the newest 30 accepted tasks and the start of each claim (`claims.md` holds
  them whole); what the reference is like is in `reference.md`. Pages were 65-110 KB, now 30-50 KB.
- **Library tasks tried again** (`reuse` in a direction): accepted tasks of earlier runs,
  `task:<name>`, or every task a library world lists, `world:<name>`, are handed in by the
  supervisor as they are, with no producer session, and evaluated like any task (copy checks against
  everything but their own library copy, the review, the reference, doing nothing, the model's
  tries), as many at once as there are trial places. Accepted, they count, are exported
  (`meta.reused`) and are parents to derive from; until judged they hold their places in the
  direction's share. One that cannot be handed in (its environment no longer loads) is refused; one
  left unscored is evaluated again ever less often, since a service, not the task, failed. The
  run report and `trajevo status` give each direction's reused tasks, and the desk hears when a
  direction's are all judged. A reused task is not added to the library again when the run ends.
- **Sizes of every trajectory.** Each record's `meta.sizes` divides its text into reasoning,
  replies, tool arguments (what the model writes) and tool results (what it reads), with its turns
  and tool calls; `summary.json` gives their averages, the run report the passing tries' reasoning
  a reply and tool calls a try, a submission's report each try's reasoning length. New setting
  `export.max_reasoning_chars` leaves out of the export a try with a reply reasoning longer than it
  (`filtered` counts them); it changes only the export and needs no fork.
- **Failed tool calls marked.** `meta.failed_call_turns` lists the assistant messages of a segment
  holding a tool call that failed, for a trainer that leaves them out of the loss; messages are not
  changed. The harness runner now records the ids of the agent's failed calls (`failed_calls` in a
  trial's `result.json`); Anthropic recordings give `is_error`. Where a recording cannot tell (Codex,
  harness trials run before 1.1.0 on the OpenAI protocol) the field is absent.
- **Reference steps the verifier does not require.** `trajevo check` runs `replay` and `nop` by
  default for fast iteration (plus `--replay-only` for a quick reference replay and changed-files
  diff), and runs bounded-concurrency ablation (`--ablate`, up to 40 agent steps) when asked, naming
  in `advice` any step whose removal changes the exported state while the verifier still passes. Old
  `logs/checks/` scratch directories are pruned automatically.
- **Seeded baseline helpers for verifiers.** The harness runner exports the seeded initial state
  (`.initial/`) automatically; `trajevo_verify` adds `initial(name)`, `unchanged(name)` and
  `unchanged_except(name, allowed_keys, section=...)` so verifiers assert untouched records directly
  instead of hand-coding SHA-256 digests.
- **Smaller producer context, balanced derivation trees, salvage handoffs, and session reuse.**
  Derive workspaces include `parent/solver-summary.md` (compact action trace),
  `parent/world-index.md` (base JSON tables and sample IDs), `parent/tool-examples.md` (verified
  working tool-call examples auto-extracted from accepted tasks on the same frozen environment),
  and a workspace file listing on `assignment.md`; `trajevo claim --check "<idea>"` searches
  existing claims without loading `claims.md` whole. `choose_parent` balances tree width and depth
  (`depth + effective_uses`) instead of forming linear 1→1→1 chains, caps each root parent family's
  total descendants across all depths via adjustable `assignments.max_family_descendants` (default
  5, `null` for unlimited), and softens selection of
  parents with unfinished derivations or bloated (>35 KB) verifiers. In the final 5% tail of a run
  target (and when a direction has only 1 slot of room left), nominal `parents_wanted` builds pause
  in favor of fast derives/salvages while preserving builds for saturated or parentless directions.
  New adjustable settings: `sessions.autocompact_tokens`, `assignments.salvage_enabled` /
  `salvage_max_revisions` / `salvage_backstop_minutes` (fresh-context rescue for unfinished tasks
  that already passed `oracle` and failed `nop`), and `assignments.tasks_per_session` /
  `session_reuse_max_tokens` (reusing a warm Claude Code harness derive session for consecutive
  tasks on the same frozen environment). The progress page adds `只看运行中的` and default-checked
  `隐藏已取消` filters (with a fixed header above the scrollable task tree), status-aware labels for
  0-submission ended assignments, `抢救` badges, peak (`max`) values in the profile table and
  histograms, and reordered profile summary cards (`方向 → 环境版本 → 题目 → 轨迹`).
  Run reports add an `Efficiency` line (2h new-task pace, yield per 100 slot-hours, unfinished
  waste share, median time to first submit).
- **The judge reads any text and asks again once.** `judge(question, criteria, text)` judges
  `text` (everything the agent said, a message it wrote into the state) instead of the final answer;
  a reply without a usable verdict is asked again once before the verifier raises.
- **A task chooses the model's reasoning effort.** `reasoning_effort` in a harness task's
  `task.json` (one of the run's levels; left out, the model's default) is sent with every try.
  The levels are the model's own: `harness.efforts` lists them with the request fields each sends
  (`{}` sends the level as it is, in `reasoning_effort` or, in Anthropic form, `output_config.effort`);
  without it they are `low`, `high` and `max`. The assignment page lists them. The skills have producers choose it from the reports
  (a level lower while the tries still pass, higher only where they fail for want of thought on a
  sound task), a deriver starting from its parent's. Reports give it beside the
  pass rate, and every exported record carries `meta.reasoning_effort` (null: the default).
- **A system prompt may state the agent's budget.** The harness-task skill lets a builder say, in
  `system.md`, how many tool calls the agent may make (the task's real limit), where the work being
  modelled tells its agents so; never by default, and never how much to think.
- **Environments of the reference's own type.** The harness-task skill lets a builder reproduce the
  reference's interface (how the tools are reached, their names, arguments and errors) and names the
  usual ways real systems are reached; records, documents and tasks stay the builder's own and every
  copy check stays. The task-texts skill leaves what all original tasks share (tool definitions, the
  system prompt) out of the reference texts.

### Fixes
- **The supervisor no longer dies counting usage while a trial is bought again**, which renames its
  recording under the scan.
- **An assignment the desk answered waited behind new work.** A blocked assignment resumes only at
  a free place, and every place that freed up went to a new assignment first; answered builds
  waited for hours. Places are now kept for the answered assignments before new ones start.
- **Ended assignments no longer wait for the desk's decision** in the run report: an assignment
  that ended while its decision was open kept it, and the report listed it.
- **A request that repeats an accepted task is reported as such**, not as "solver failed", in the run
  report and the wiki.
- **An RL task the model passes never or always does not count, whatever the band**: it gives the
  model nothing to learn from. A band that holds no pass rate strictly between none and all of
  `harbor.attempts` tries is refused.
- A trial of the evaluation container no longer stalls every other trial of its evaluation while it
  waits for the container's lock.
- **Silent normalization of inclusive Anthropic relay usage.** Some relays place total
  `prompt_tokens` into Anthropic `input_tokens` alongside `cache_read_input_tokens`, double-counting
  context and causing premature auto-compaction. The gateway now normalizes such SSE and JSON
  responses silently (keeping `raw_usage` in the recording and auto-disabling on standard exclusive
  schemas), and `Recent.compact` avoids redundant diffs.
- **Host stability on Windows.** `local.resolve` caches resolved CLI paths against transient PATH
  misses, atomic file replacement retries longer under transient `PermissionError` locks, and
  periodic supervisor exports defer on transient `PermissionError` rather than crashing the loop.

### Design Rationale
- A model's own pass rate is the only difficulty that means anything for the data it makes: in RL
  the environment must produce on-policy rollouts of the model being trained, and in SFT the model
  chosen to make the data is the one whose verified work is kept. A second model to grade a first
  one's tasks added a service to depend on (one target model's outage held a run's verdicts for
  days) and a split in the data with no use left.
- Every passing try is kept rather than the shortest: several correct paths through one task are
  worth more to train on than one path seen several epochs, and choosing by length would bias the
  data towards what is short rather than what is right. Length is measured on every record
  (`sizes`) so a trainer, or `export.max_reasoning_chars`, can choose.
- Length bands by tool calls are gone: an evaluation of the 516-record dataset showed the trained
  model hitting no step limit, while its context ran out on reasoning. Quotas of tool calls managed
  the wrong length and cost the planner, the desk and the producers a whole mechanism.
- Reasoning is not shortened by asking for it: a prompt that tells the model to think less changes
  the behaviour the data is meant to show. The endpoint's own effort knobs were measured and did not
  change the reasoning length beyond the spread of repeated tries.
- Reusing library tasks makes data at the cost of trials alone: a producer session takes hours and
  most of a run's tokens, while the library holds hundreds of verified tasks and their worlds.
  Evaluating them in full again, review included, keeps them to today's standard.
- A check belongs where the thing it checks is made: a try's credentials when it is judged, a
  verdict's file when it is used, the whole ledger when the data leaves the run. Checking everything
  again on every round guarded nothing more and grew with the run, until a hand-in, a status and an
  export each took minutes.
- Producers are made faster by giving them less to read again, never by having them think less:
  their effort stays the model's default, since the tasks they write are the data's quality.
- The versioning rule changed rather than the code keeping old settings alive: what must survive a
  release is the data (run directories, the library), which the two format numbers protect.

### Notes & Caveats
- **Configurations must be edited**: delete `roles.student` (and its endpoint, if it served only
  the student), the `student` and `length` sections, `export.student` and `export.tokenizer`. `harness.attempts` and
  `harbor.attempts` now set how many times the run's model tries each task; `mode: rl` needs
  `harbor.attempts` of at least 2, and its band is `difficulty.rl_pass_rates`.
- Runs whose recorded configuration has a student or length bands (1.0.0's `smoke-1-0`, and runs
  made on development builds of 1.1.0) do not continue under 1.1.0; their directories, exports and
  library items stay usable.
- Directions no longer take `limit`, `bounds` or `bands`; a plan that has them is refused.
- `student_sft.jsonl` is no longer written; `meta.source`, `meta.student_pass_rate`,
  `meta.length_band` and the length counts of `summary.json` are gone, and `summary.sizes` is one set
  of averages.
- The runner and `trajevo_verify` are bind-mounted into a run's evaluation container from the
  installed package, so no image rebuild is needed; a container started before upgrading may keep
  the earlier runner until it is made again. Trials it runs have no `failed_calls`, and their
  records leave `failed_call_turns` out.
- A library sample (38 tasks, one per source run and direction, made by versions 2.5.0 to 1.1.0)
  replays its reference and fails doing nothing under 1.1.0; for 3 of them the step-removal check
  names a reference step the verifier does not require.

## [1.0.0] - 2026-11-14
Run format 1, library format 1.

### Features
What TrajEvo does at 1.0.0, the baseline later versions are told against:
- **The desk** (a Claude Code conversation in Paseo's `trajevo-desk` project) turns a data request
  into a run: it analyses the material, declares the original tasks (`trajevo references`), plans
  a target and directions (`trajevo plan`), sets the load from the measured facts of the run report
  every `desk.review_minutes`, and guides directions or single assignments (`trajevo tell`, `end`).
- **Production**: the supervisor hands out build, derive and adopt assignments, each a fresh Claude
  Code or Codex session on the host that makes one task in at most `assignments.max_revisions`
  evaluated revisions; used-up revisions wait for the desk's decision. Places follow what produces;
  directions saturate or pause on failing streaks.
- **Two tracks**: the self-built harness (tool-calling and conversation tasks on MCP environments,
  in one evaluation container per run) and Harbor (tasks that need a terminal, files or real
  software, on base images a build assignment makes).
- **Evaluation** of every revision: checks against the original tasks and against accepted tasks of
  this and earlier runs, the judge's review, the reference, doing nothing, the solver and,
  optionally, the student (`roles.student`, the model the data is for). Every stage is kept and
  reused, nothing is bought twice, and every verdict is in a hash-chained ledger.
- **Modes**: `sft` (trajectories of both tracks, tasks the student finds easy left uncounted) and
  `rl` (Harbor tasks whose student pass rate falls within `student.rl_pass_rates`).
- **Export**: `sft.jsonl`, `trajectories.jsonl`, `rollouts.jsonl` (and `rl_tasks.jsonl`,
  `rl_rollouts.jsonl` in RL mode) with the tasks, environments and base contexts they use and a
  manifest; `trajevo merge` joins runs' exports, leaving repeats out.
- **Project memory**: the wiki (what runs learned) and the library (what they made: references,
  worlds, accepted tasks), which later runs start from.
- **A read-only progress page** (`trajevo web`).
- **A run directory grouped by what each part is for**: `plan/` (the desk's plan), `references/`,
  `shared/` and `work/` (what assignments read), `evidence/` (frozen tasks and environments,
  verdicts, evaluation evidence, the model calls of solvers, students, simulated users and judges,
  the ledger: everything counting and export rest on), `export/`, `logs/` (the supervisor's log,
  events for the desk, message threads, session events and producer sessions' model calls, job
  logs, usage) and `private/` (tokens, gateway configuration, session homes, process records,
  locks). `core/state.py`'s `Layout` names every path.
- The gateway writes each role's model calls to its folder: producer and desk calls to
  `logs/model-calls/`, the others to `evidence/model-calls/`.

### Design Rationale
- The test versions changed the run layout seven times without rules, and their numbers did not say
  whether a run could continue. Numbering again with written rules, and two format numbers apart
  from the version, says that at once.
- `run.json` names its format `format`, not `schema_version`: a run of the test versions has no
  `format` and can never pass for a current one, whatever its old number.
- The layout follows who reads what. Export reads `evidence/` only; hundreds of megabytes of
  producer sessions' traffic stay in `logs/`; `private/` holds only what must never be shared. The
  ledger records paths relative to `evidence/`.
- Code that read the test versions' runs is gone: reading runs of any format (wiki, library),
  library items marked outdated and brought up to date, the retired `export.pairs` setting, a run
  target summed from shares, plans given as a bare list, report states and recordings of earlier
  formats, session passwords of the container era.

### Notes & Caveats
- Runs of the test versions cannot be opened. Their exports stay usable as they are; the library
  keeps their accepted tasks (cross-run repeat checks, seeds) and the wiki keeps what they recorded,
  published even though their runs are no longer in the project.
- The first `trajevo plan` of a run must name its `target`; a plan is always
  `{"target": N, "directions": [...]}` (`target` may be left out later).
- A configuration that still has `export.pairs` no longer loads: delete the line.
- The gateway image changes: run `trajevo setup` after upgrading. A gateway whose mounts are of an
  earlier layout (the desk's, which keeps running) is removed and made again on its port.
