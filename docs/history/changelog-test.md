# Changelog of the test versions (0.6 – 2.10.1)

These version numbers are retired. TrajEvo is numbered again from 1.0.0 (the rules are at the top
of the [CHANGELOG](../../CHANGELOG.md)); the 1.x and 2.x below have nothing to do with the versions
after it. Run formats were numbered again too: the runs of this stage (`schema_version` 1 – 7)
cannot be opened from 1.0.0 on.

---

## [2.10.1] - 2026-11-14
Compatible with 2.2–2.10 runs; no image changes. Fixes from an outside review of 2.9 and 2.10.
### Fixes
- **An RL export could write a credential.** `rl_rollouts.jsonl` kept a student try's context even when it held a run credential or a source label; SFT export drops such a trajectory. Such a try now keeps its reward and its problems with no context.
- **An RL export left out counted tasks.** RL tasks were taken from the solver trajectories the SFT export keeps, so a counted task whose solver trajectory was a duplicate, too long or changed after evaluation vanished from `rl_tasks.jsonl` and its `tasks/` copy was removed. They are now the run's counted revisions, whatever became of the solver's trajectory.
- **A band no pass rate can reach is refused.** With `mode: rl`, `student.rl_pass_rates` must hold some k/`student.attempts` (one try and the default band held none: no task could ever count).
- **One more revision asks for the right change.** A task accepted but not counted was taken for a near miss when its assignment used its revisions, and by default got one more revision with "make it shorter or clearer". It now gets one with "make it harder" (or, in RL mode, "make it easier while the solver still passes"); the closing message says none was accepted and counted.
- **A build that made an uncounted parent does not pause its direction.** It made a task to derive from; the pause counts only builds that made nothing.
- `trajevo merge` carries `rl_tasks.jsonl` and `rl_rollouts.jsonl` (each line with its `run`); they were dropped.
- The gateway tokens a run adds for a new role are written under a lock.
### Notes & Caveats
- Four tries estimate a pass rate roughly: a task the student solves 90% of the time passes three or fewer of four about a third of the time. Raise `student.attempts` where the band matters more than the cost.

## [2.10.0] - 2026-11-14
Compatible with 2.2–2.9 runs; no image changes.
### Features
- **RL runs (`mode: rl`).** A run can make tasks for reinforcement learning instead of SFT trajectories. It needs `roles.student`, the model being trained, and takes Harbor tasks only (a harness task is refused when handed in), since the rollouts run on Harbor. A task the solver passed is tried by the student `student.attempts` times (4); it counts towards the target and is exported when the student's pass rate is within `student.rl_pass_rates` (0.25–0.75, both ends included: one to three passes of four). One it always passes is sent back for a harder version, one it never passes for an easier one the solver still passes; both stay accepted parents meanwhile. The export adds `rl_tasks.jsonl` (each Harbor task with its pass rate) and `rl_rollouts.jsonl` (every student try with its reward and, where the recording allows, its whole context), beside the tasks and base image contexts already exported in Harbor's own format and the solver's trajectories. The run report and the desk's skill speak of both ends of the band.
### Fixes
- A run started before 2.9 could not be continued: the `student` settings 2.9 added were missing from its recorded configuration, so the check took them for a change that needs a fork. Settings added to TrajEvo since a run started now take their defaults when its configuration is compared; one that differs from them (a student it never had) still needs a fork.
### Notes & Caveats
- Checked end to end on the `order-audit` Harbor example with the solver's own model as the student (2 tries, Claude Code): a harness task was refused, the Harbor task was accepted, the student passed both tries, so it did not count and its producer was asked for a harder one; `rl_data` listed the task and both rollouts with their whole context.
- The student's pass rate is measured with `roles.student.harness` (Claude Code or Codex). Trained with another agent, the same model may pass a little more or less often, so the band is an estimate of where its learning signal lies.

## [2.9.0] - 2026-11-14
Compatible with 2.2–2.8 runs; no image changes. Without `roles.student` nothing changes.
### Features
- **A target model measures the SFT data (`roles.student`, optional).** When a run configures the model the data is for, every task the solver passed is tried by it `student.attempts` times (4) on the same harness, as its own role with its own gateway token and records (`<key>-student-NNN`), and its pass rate is kept with the submission, shown in the producer's report with the transcripts, in the run report per direction and on the progress page. A task it passes more often than `student.max_pass_rate` (0.5) teaches it little: with `student.easy: uncounted` (the default) it stays an accepted task and a parent, but it does not count towards the target, is not exported, and its assignment goes on with a report asking for a harder version under the same name (a counted revision replaces it); with `counted` it counts and exports as before. Exported records carry `student_pass_rate`. A student try lost to a service leaves the task unscored until it is handed in again, as for any stage.
### Design Rationale
- SFT data is worth most where the target model fails: a task it already solves adds little. Measuring it only on tasks the solver passed keeps the cost to the tasks that could be exported. RL data will need its own rule (a pass rate within a band over several rollouts, and runnable environments) and is not part of this version.
### Notes & Caveats
- `roles.student` and `student.*` are part of the run's configuration identity: adding them to a running run needs `trajevo fork`.
- On the Harbor track the student runs with `roles.student.harness` (Claude Code or Codex), which must reach its endpoint.
- Checked end to end on the conversation example with the solver's own model as the student (2 tries): both passed, so the task was accepted but not counted, its producer asked for a harder version, and the export left it out; the student's calls were recorded under its own role. The Harbor track's student was not exercised.

## [2.8.7] - 2026-11-14
Compatible with 2.2–2.8 runs; no image changes.
### Fixes
- `interfaces/notify.py` did not parse on Python 3.11, which `requires-python` allows: a nested f-string reused its outer quotes, legal only since 3.12. Every source file now parses on 3.11.
- `uv.lock` holds `psutil`, a dependency since 2.8.0.
- The descriptions of `agents/`, `interfaces/` and `agents/host.py` say what they hold now (they still named the desk's MCP tools and an authors' note helper, both gone).

## [2.8.6] - 2026-11-13
Compatible with 2.2–2.8 runs; no image changes.
### Changes
- **The supervisor's round reads the run once.** Each round it read every submission file again for each direction's pause and saturation, for each hop of a task's lineage, and for each running assignment's revision count and last submission, and checked the whole ledger again for each direction: on the second 200-task run (395 submissions) about 6 s a round against a 3 s poll. Now `Store.submissions()` keeps each file's text by size and modification time and reads only what changed (each call still returns new objects), `Store.submission()` shares that cache, the ledger's chain is checked again only when the ledger changes, and a round reads the submissions once and passes them to every check. The same round takes 0.1 s once warm. Found by an outside review.
- `Supervisor.tend()` (about 125 lines) is split into one assignment's round (`tend_one`) and its steps: ended or set to wait for the desk (`settled`), warned (`remind`), not answering (`unanswered`), waiting for the desk (`waiting`), its turn's outcome (`after_turn`). Behaviour is unchanged.

## [2.8.5] - 2026-11-13
The gateway image changes: run `trajevo setup` after upgrading.
### Fixes
- **A harness trial bought again could not be read back.** Since 2.8.3 the rerun moves the failed run's recording aside before it starts, but the gateway, a long-lived process, kept that log's line count and its recent requests: the rerun's first request (the same system prompt and opening as the failed run's) was stored as a difference from a line of the moved file, so reading the new log found no base for it, and none for any line after. The trial was then refused as "unsupported or missing model context" though the solver had passed. When a log it has written to no longer exists, the gateway now starts it again at line 0 and stores nothing in it against the old one. No run had reached this path yet (no `.abandoned` recording exists). Found by an outside review.
- `trajevo tell` no longer starts the supervisor of a completed run again (it only exported, added the run to the library and announced its end once more); `trajevo start` still does, for verdicts that came in after completion.
- The progress page's session endpoint no longer returns `waiting_permission`, left from the Paseo producer sessions of before 2.2.

## [2.8.4] - 2026-11-13
The gateway image changes: run `trajevo setup` after upgrading (a producing run's gateway takes it when recreated).
### Fixes
- **The gateway sends a request again when its pooled upstream connection was already closed.** aiohttp reuses kept-alive connections; one the upstream had closed failed while the request was being written (`ClientConnectionResetError: Cannot write to closing transport`), before anything reached the upstream, and the gateway answered 502. In the third run that was 56 of 81 failed producer calls in an hour, about a quarter of all producer calls; each cost the session a retry with backoff. It now sends on a new connection, up to `STALE_RETRIES` (2) times; nothing is bought twice. After the run's gateway was recreated, 1 of 140 producer calls failed in the next seven minutes.
### Changes
- The progress page's overview shows, beside the average pace, the pace of the last two hours and, while the run produces, the time the rest of the target takes at it. The task list on "tasks and sessions" fills the window's height and stays in view while the session beside it scrolls.
- The overview's four cards: accepted tasks (with the trajectories and SFT records exported, and how many wait for the next export), assignments at work, the pace (the last two hours, the average, the time left) and the time so far; the trajectory card repeated the task count. "Files" becomes "training data and files": the exported files first, each explained, then the run directory with what each top-level entry holds. "Log" becomes "supervisor log", says what it records and can show errors and warnings only; the supervisor now logs each assignment's end and why.
- `docs/internals.md`: the processes and how they talk, the locks, freezing and revision names, the gateway (tokens, routing, retries, record format, incremental storage), producer sessions and message delivery, evaluation processes, the harness container's isolation, the ledger, the copy-check algorithms, trajectory reconstruction, export and merge, desk notices and archiving.
- `docs/workflow.md` gains a section of rules (assignment states, saturation and pausing, parent choice, how a verdict is put together, both copy checks, budgets, credentials, retries, Harbor recovery, how a run ends, merging, archiving, the export format), checked against the code after a fresh reader who saw only the docs answered questions about the system's behaviour; statements the docs had wrong are corrected.

## [2.8.3] - 2026-11-12
Compatible with 2.2–2.8 runs; no image changes. Export the runs again (and merge them again) to apply it to what they already hold.
### Fixes
- **A harness trial bought again after a service failure exported two records.** The rerun was recorded in the same log as the run that failed, so the failed run's opening calls became the trajectory's main segment and the real conversation was taken for a subagent. The second 200-task run exported 210 SFT records for 200 trajectories: 6 trajectories carried an abandoned opening of 1–6 calls. Now a rerun of a solver trial starts a recording of its own (the failed one stays beside it as `<job>.abandoned-<ns>.jsonl`, still counted in usage); on the harness track, which has one conversation per trial, only the last conversation in a recording is the trial; and on both tracks a conversation that ended in failed calls and was followed by another is not trained on. Re-exported: 200 records for 200 trajectories in each run, 400 in the merged export.

## [2.8.2] - 2026-11-12
Compatible with 2.2–2.8 runs; no image changes.
### Changes
- **Skills say how, briefs say what.** What 2.7.0 wrote into the skills from one evaluation (a share of tasks whose right outcome is not doing what was asked, tasks offering most of a world's tools, tool use written only in documents, a derive list of those) is taken out: every later run, whatever its request, would have leaned that way. The harness-task skill keeps the general craft (a catalogue of operations, errors an agent can act on, rules in the data, an outcome that follows from the rules). The desk skill says what a run should train more of goes into its briefs and `trajevo tell`, that an evaluation's failures are named there as abilities, never as one benchmark's interface, and that the desk passes on what the evaluation shows and the material does not, since builders read only the material. The derive skill sends a session to its brief and guidance first.
### Design Rationale
- The second run's briefs carried those asks anyway; the third need not inherit them from the skills.

## [2.8.1] - 2026-11-12
The runtime image changes: run `trajevo setup` after upgrading.
### Changes
- Claude Code 2.1.322 and Codex 0.167.1 in the runtime image (were 2.1.201 and 0.164.0), still pinned. The versions Harbor installs for its solver are now read from the image's Dockerfile (`evaluation/harbor.py` kept its own copy, which would have left Harbor installing the old version).
- The rewardkit verifier's Python packages are pinned (`resources/images/runtime-requirements.txt`), to the versions the image held: resolved anew at each build they drift (a build now would take openai 3.x instead of 2.x and a newer litellm), and on a slow index pip backtracked into old releases until it gave up.
- Claude Code's platform package (about 340 MB) is installed by name, so a failed download fails the build instead of leaving an image without its binary; npm retries slow downloads.
- `trajevo setup` passes the host's `HTTP(S)_PROXY` to image builds (a proxy on the host's loopback through `host.docker.internal`) and allows a build three hours.
- The `order-audit` example says its input must stay unchanged, as its verifier checks.
- The derive skill lists what a derived task may change and what it may not, on both tracks: everything in the task's directory (on the harness track including its own `system.md` and `task.json`) but not the world it runs on.
- `docs/workflow.md`: the whole flow from request to training data, how each track builds its world, writes its tasks and runs its trials, and what every step leaves behind; the READMEs and `docs/architecture.md` point to it.
### Notes & Caveats
- Checked with a Harbor submission of `order-audit`: the solver ran Claude Code 2.1.322 and the task was accepted. The Codex solver was not exercised.
- Harness trials do not use these CLIs; runs already producing are unaffected.

## [2.8.0] - 2026-11-11
Compatible with 2.2–2.7 runs (same run format); no image changes. A new dependency, `psutil`: reinstall (`uv tool install .`, or `uv sync`).
### Features
- **The desk decides when revisions are used up.** An assignment whose `assignments.max_revisions` revisions were all refused no longer ends at once: its session's process stops (it resumes with `--resume` if it goes on), its place goes to other work, and the run report lists it under "Waiting for your decision" with its last verdict and its default. `trajevo tell <run> <assignment> "…"` gives the same session one revision more with the desk's advice; `trajevo end <run> <assignment> --reason "…" [--drop-parent]` ends it (and derivation from its parent). The desk may grant `assignments.extra_revisions` (2) in all. Without a decision within `assignments.decide_minutes` (20), a near miss (only the solver failed, with partial credit of at least 0.8 or out of tool calls) gets one more and the rest end as before.
- **The run report measures the machine** for the desk to set the load from: free memory and, on Windows, commit room (past the commit limit new processes fail whatever RAM is free), what the producer sessions hold in RAM and commit (in all and each), the CPU, the programs holding the most memory, and each role's model calls that succeeded in the interval. It says when the supervisor started again within the interval. `trajevo status` adds the commit room. The report comes every 30 minutes by default (`desk.review_minutes`, was 15).
- **The load is the desk's.** The desk skill: work out from the measured numbers how many more sessions fit, change the load in steps and check the next report; a figure someone mentions is an input, not a setting; keep the trials in step with the producers.
- `trajevo wiki show` indexes each original text once (runs and the library share them), keeps the index on disk until a corpus changes and checks each text once per command: 59 s to 17 s with three runs and the library.
- Chinese docs keep the code's names for its concepts (`<run>`, `<direction>`, `<assignment>`), naming each in English where it is first introduced.
### Fixes
- A session whose turns failed several times in a row (the model service or its process, not the producer) now ends its assignment as cancelled: it no longer counts towards pausing or saturating its direction. A model outage in the second 200-task run ended 59 assignments as unfinished and paused or saturated every direction.
- The harness-task skill says `trajevo_verify` is on the verifier's path when the host runs it; a producer searched the disk for it.
### Design Rationale
- In the 200-task run, 39 of 213 derive assignments ended after three refused revisions, about a fifth of the derive time; 38 had worked on one task throughout, 10 had last reached partial credit of 0.8 or more and 7 had run out of tool calls, and 18 of their parents were later derived again from scratch. A fourth revision for everyone costs about as much as a new assignment; one for a near miss, decided by the desk with the run in view, saves the session's context and work.
- The desk decides through the run report, not an event per assignment, so it is not woken 40 times a run; a default keeps the run going when it does not answer.
- The report gives measurements, not a number of sessions to run: the desk weighs them with what it knows of the run, as an operator would. A fixed estimate per session (0.1–0.3 GB) was dropped: measured, a session holds about 0.15–0.2 GB of RAM and commits about 0.4 GB.
- A model outage is not the producer's failure, so it should not change which directions get places; the desk lowers the load when calls fail.
### Notes & Caveats
- A run continued under 2.8 applies the new rule to assignments that use their revisions from then on.

## [2.7.0] - 2026-11-10
Compatible with 2.2–2.6 runs (same run format); no image changes.
### Features
- **No repeats across runs.** A submission is also checked against the tasks earlier runs of the project accepted (the library's, retired ones aside): the same reference solution, or a request that mostly repeats one (`leakage.max_sibling_containment`), is refused, naming the run it repeats. A seed is not compared with its own earlier copy.
- **`trajevo merge <name> <run> <run> …`** (`production/merge.py`): several runs' exports as one dataset in `exports/<name>/`. Each export must match its manifest; records carry their run in `meta.run`; tasks, environments and base contexts are copied once; a task that repeats one of an earlier run in the list is left out with its records and named in `summary.json`; the manifest names each source export by its manifest's hash.
- **Skills ask for what agents get wrong, in general terms.** The harness-task skill: some tasks offer most of a world's tools, some tools are used as the world's documents say, the world fails as real systems do and tasks have the agent recover; and a share of tasks whose right outcome is not doing what was asked (not allowed, not possible, someone else's to decide, possible only in part), checked by what stays unchanged and the reason given. The derive skill offers the same as ways for a derived task to differ. The desk skill: briefs ask for these besides the reference's own work, an evaluation of a model is read for such general asks (never one benchmark's interface), and a later run on the same material plans on what the earlier runs did not cover.
### Design Rationale
- A model evaluated on the two references of the 200-task run failed mostly in ways the run's data barely trained: it never had to stop, hand over or refuse (0 of 200 reference solutions end without a change, against about 13% of the tau2 banking tasks), its calls rarely failed (2.2%), and it always chose among about 20 tools picked for the task. These are general abilities, so the skills ask for them without imitating either benchmark's interface.
- A second run on the same worlds would otherwise remake the first run's tasks; the library already holds them, so the check reads it rather than a list of runs.
### Notes & Caveats
- The cross-run check adds about 5 s per submission with 200 library tasks.
- `exports/` is ignored by git like `runs/`.

## [2.6.0] - 2026-11-10
Compatible with 2.2–2.5 runs (same run format); no image changes.
### Features
- **Progress page around directions and a task tree** (`trajevo web`, four tabs): the overview shows accepted tasks against the target, trajectories, assignments at work against the load, each direction's share, cap, parents, live work, rejections and whether it is saturated or paused, and the latest run report; "tasks and sessions" shows each direction's tasks as a tree, a derived task under its parent (optionally accepted ones only), and a task's revisions with their verdicts and reasons, its session's transcript and messages; then the run's files and the supervisor's log. The overview and the session list no longer repeat each other.
- **Derive pages carry their parent** (`production/parent.py`): `assignment.md` shows the parent's files inline (whole when small, JSON compacted, within a page budget) and, on the harness track, the tools of its world with their arguments, as the host lists them. The derive skill asks for few steps: read the page once, write whole files, submit early. In the 200-task run, derive assignments after the change took 39 minutes and 72 tool calls on average against 93 minutes and 145 before, at the same acceptance rate (81–82%).
- **Examples for the harness track** (`examples/harness/`): a card servicing back office (agent and user-side MCP servers, policies in the data, a selftest) with a tool_calling and a conversation task. The Harbor examples move to `examples/harbor/`. All pass `trajevo check`.
- README: a flowchart of how a request becomes trajectories, the progress page's tabs, parallel derivation.
### Fixes
- The supervisor ran out of memory counting usage: it read a whole recording (up to 128 MB, about 1 GB parsed) at once. Usage is now counted a line at a time (peak about 5 MB) and cached per file until it grows.
- A task's page on the progress page took 16 s and could fail while a submission was being written: ledger digests are cached by size and modification time, the run's secrets are read once per request, the work runs off the event loop, and a run file caught mid-write is read again.
- `trajevo archive` also removes each ended session's environment file (`private/<assignment>-env.json`, its gateway tokens), and a whole-run archive every session's, including one still marked running in a run that ended before 2.4 cancelled them.
- The desk skill said a direction whose seed was dropped makes a parent of its own meanwhile; it does so only when it has nothing else to derive from, otherwise up to its `parents`.
- The collect skill is in English like the others, and names the material index the builders use (`materials/sources.md`), not a `manifest.jsonl` nothing reads.
### Design Rationale
- A derive session spent most of its calls opening the parent's files and the environment's servers one by one; the host already has both, so the page shows them once.
- Session environment files only serve to start a session again; an ended assignment never does, and its tokens stay in `access.json` for redaction.
### Notes & Caveats
- Run `trajevo setup` so the desk's own copy of the skills picks up the desk and collect skill changes; producer sessions get the current skills at every start.
- Runs archived before 2.6 keep their session environment files until archived again.

## [2.5.0] - 2026-11-09
Compatible with 2.2–2.4 runs. The gateway image changes: run `trajevo setup` after upgrading so recordings are stored incrementally.
### Features
- **Incremental model recordings** (`data/compact.py`): the gateway stores each request as its difference from a recent one of the same log (equal fields named, a conversation only its new messages); every reader rebuilds it exactly. An agent resends its whole conversation every call, so a whole-request log grew with the square of its length (one producer session of 363 calls: 128 MB).
- **`trajevo archive <run>`** (`production/archive.py`); on a producing run it shrinks the assignments that have ended, on an ended run all of it: producer recordings rewritten incrementally, session event streams gzipped (the progress page still reads them), session homes, check scratch and finished job records removed. Export inputs, evaluations, the ledger and solver recordings stay as they are. Session homes are also removed as each assignment ends.
- **Export manifest**: `export/manifest.json`, written last, names the TrajEvo version, the run and its configuration hash, the harness's hash and the runtime image, and the size and hash of every exported file; an export without it is still being written. The export carries only the base image contexts its tasks use.
- **Archived runs**: runs of older formats live in `runs/_archive/`; the wiki and the wiki's source checks read them, the library keeps what they made. `trajevo library add-world <dir> <name>` adds an environment made outside a run.
### Simplified
- One copy policy for tasks, harness tasks and base contexts (`leakage._copied`), which also fixes the harness check leaving `task.json` out of the benchmark-label check; a task's private files are compared with a precomputed index of the environment instead of rehashing it per file.
- A recording is read once per check (`trajectory.load`), the tokenizer once per export, and usage counted once per recording until it grows.
- Doing nothing is not bought when the reference already failed.
- Seeds are marked on their submission when handed in (`seed`); counting and export read the mark instead of the assignment bookkeeping. Accepted tasks counted one way everywhere (submit reports, wiki: one task across its revisions).
- `trajevo status` from a producer session skips Docker and console queries; a finished run asks a closed desk conversation less and less often (up to every 5 minutes) instead of every 5 seconds.
- Removed: `recorded_config` (stopping a session needs its process only), the unused name validator, `trajectory.summarize`, the duplicate JSONL and Dockerfile-base readers, the verifier judge's own HTTP client (it uses the harness model client), the web page's connection endpoint, the second copy of every producer's skills.
- Snapshots leave out `__pycache__` and stay valid when bytecode appears in them later.
### Notes & Caveats
- A run continued after `archive` starts its sessions anew.
- Recordings written before 2.5 stay whole until archived; old and new records read the same.
- Incremental records need the new gateway image (`trajevo setup` rebuilds it); a gateway started from the old image keeps writing whole requests, and a log may mix both. Logs written before stay as they are (solver logs are hash-checked by export, so they are never rewritten). A request whose base line was lost to a crash is marked `missing_request_base`, and its trajectory is not exported.

## [2.4.0] - 2026-11-09
Compatible with 2.2 and 2.3 runs: a run without a target wants the sum of its directions' counts, as before.
### Features
- **A target, and places that follow what works.** `trajevo plan` takes `{"target": N, "directions": [...]}` (`target.json`); the run completes at its target. A direction's `count` is its share: places go first to directions below their share, then to those that can take more, up to their `cap` (new, default `count × assignments.over_share`, 2). A direction that stalls leaves its places to the ones that produce.
- **Derivation never waits for parents.** A direction derives from its first accepted task at once, beside its build assignment: given places, a direction with something to derive from gets a derive first, then its build. No places are held back for parents still wanted.
- **Saturation.** When `assignments.saturation` (3) derive assignments of a direction in a row end without an accepted task since its newest parent, the direction is saturated: its derives wait while a build assignment makes a new parent, whatever its `parents`. Event `direction_saturated`; `trajevo status` shows it.
- **Paused means failing builds.** A direction pauses for the desk when `budget.unfinished_assignments` (now 2) build assignments in a row fail; failing derives saturate it instead. A direction with nothing to derive from (a dropped seed, or every parent at the depth limit) gets a build.
- **Run report** every `desk.review_minutes` (15) while a run produces (`interfaces/digest.py`): each direction's accepted and rejected tasks in the interval with the main reasons, saturated and paused directions, what is at work, how many more assignments would start with more places, the host's free memory, trial and Harbor slots, unscored submissions and model errors, and what to adjust from it. `trajevo status` adds the target, caps, saturation, `waiting_for_places` and host memory.
- **The desk steers.** The desk skill and role: start producing as soon as one direction is clear and add the others while it produces; the plan is a guess until the run has tried it; set the load and move shares from the reports.
### Fixes
- Usage reports no longer count Claude Code's token-count requests, which the upstream answers 404, as model errors (924 of the 200-task run's 1,085 producer "errors").
### Design Rationale
- Environment-scaling work (AutoEnvScaling's pool, AWM's per-scenario pipelines, APIGen-MT's filtered blueprints) schedules from what has been accepted and over-generates where it works, instead of fixing per-branch quotas up front. In the 200-task run under 2.2 all 25 parents came before most derivations, because builds took every place and places were held for parents still wanted; a failed parent or a direction that stops yielding left its quota stuck.
- Shares with caps keep the operator's balance between directions as a preference, not a rule, and still bound how far one direction can take over.
- The report gives the desk numbers to act on at a steady pace: milestone events said what happened, not where places were short or whether the machine could take more, and the desk never changed the load on its own.
### Notes & Caveats
- The target is fixed by the first plan (the counts' sum when none is named; for a run planned before 2.4, at its next plan): later shares move places, not the goal, until a plan names another target.
- With few places a direction alternates derive and build assignments, so the parents it wants still come.
- `parents` is now a minimum; more parents follow saturation.
- `budget.unfinished_assignments` counts build assignments only, default 2 (was 4, any assignment).
- The report's "would start with more places" counts up to 50.

## [2.3.0] - 2026-11-09
Compatible with 2.2 runs (same run format): a 2.2 run continues under 2.3.
### Features
- **Project library** (`.trajevo/library/`, `production/library.py`, `trajevo library list|show|add|note|retire`): what earlier runs made, kept for later ones. When a run ends the supervisor adds its reference texts with the desk's analysis (`references/analysis.md`), its plan and how each direction fared, each direction's world as its newest accepted task ran on it (environment or base image context, summary.md, notes.md) and its accepted tasks with their report and transcript. Each item records its run and format; items of runs before 2.2 are marked outdated. The desk notes and retires items; nothing is deleted.
- **Starting from the library**: a direction may name a `world` (copied into it at `trajevo plan` while it has none; its builders extend it) and `seeds`, accepted tasks of earlier runs. Each seed gets an **adopt** assignment (adopt skill, adopter role, offline): it brings the seed and its environment up to date and hands it in to the new run's full checks. An accepted seed is a parent to derive from; it is not counted among the direction's tasks and not exported. With seeds, `parents` may be 0. A seed that could not come in is tried again after the desk speaks about the direction; event `seed_dropped`.
- **The harness track trains tool use**: the desk chooses the track by what the data should teach, and the skills say what the harness track is for (choosing among similar tools, exact arguments, chains, reading before writing, recovering from errors, policies, asking the customer) and what it lacks (no shell, files or compaction, so a task fits one conversation). Verifiers may check calls with `actions()` when the state cannot show a rule. Derive assignments name the tool-use skill they add. New feedback-only review criterion `fits_the_track`.
- **Tool coverage**: build and derive pages and `trajevo status` show which of a harness direction's tools its accepted tasks' reference solutions use, and which none does.
- The wiki reads runs of every format again, and publishes what the desk records outside a run: before, only the newest run format's runs (and none of the desk's lessons) reached `trajevo wiki show`.
### Fixes
- A Harbor task's base image contexts are copy-checked against the run's originals with the task: before, material a build assignment put into a base image was never checked, and a library base would have entered a run unchecked.
- A retired library item, or one whose environment or base context is missing, cannot be named as a world or seed; `trajevo plan` checks every one before it copies anything.
- `trajevo references` refuses a change for a run with submissions before it copies anything, so the declared corpus stays intact.
- The export holds only the tasks and environments its records use: superseded or filtered ones are removed.
- When a run completes, assignments still running end as cancelled instead of staying `running` with a stop time.
### Removed
- `export.pairs` (it never changed the export; a configuration that still has it loads, and runs recorded with it continue), unused helpers (`copy_in`, `safe_relative`, `run_digest`, `accepted_by`, `project_of` in the wiki), the unused `first` argument of assignments, the pending-permission handling no local session reports, and the Paseo iframe of the progress page.
### Design Rationale
- The library keeps work products and the wiki keeps knowledge: an earlier analysis saves the desk its reading, an earlier world saves a build assignment its first hour (most of a build's time went into the world), and a seed starts derivation at once. Everything reused passes the new run's checks again (copy check against its own originals, its accepted tasks, the judge), so the library never carries a question past the leak checks.
- Seeds are not counted, so a run's tasks are always new work and the same task never appears in two runs' exports.
- Formats instead of migrations: TrajEvo does not convert old items itself; it says what changed, and an assignment, which can read the current skills and test the result, brings an item up to date.
- Choosing the harness track by what it trains keeps tasks that need a terminal or a long horizon off a harness that cannot run them, and points harness tasks at what makes tool-use data valuable (tool variety over task count, as SynthAPI reports).
### Notes & Caveats
- A run adds itself to the library only when its supervisor ends; add earlier runs with `trajevo library add <run>`.
- A library world of a Harbor direction brings its base image context; the image is built again under its old tag when missing.
- Tool coverage counts the reference solutions' agent calls; what the solver actually called is in the transcripts.

## [2.2.0] - 2026-11-08
Not compatible with 2.1 runs: start a new run; a 2.1 run cannot be continued, its files stay.
### Features
- Producer sessions run as plain CLI processes on the host (`agents/local.py`): Claude Code (`claude -p --output-format stream-json`, one process per turn joined by `--session-id`/`--resume`) or Codex (`codex exec --json` / `exec resume`), each with a home of its own and gateway tokens only. A turn's state is its process and its last `result` event; a turn that crashed or failed is resumed; one session failing touches no other. Only the desk stays in Paseo. `trajevo web` shows each session's events as they come.
- Two kinds of assignment. A **build** assignment reads the reference like the desk, may collect material, builds or extends its direction's world (the harness environment in `work/<direction>/environment/`, or a Harbor base image from `work/<direction>/base/` with `trajevo base build`), keeps `summary.md` (the reference described for derivers) and makes one parent task; one per direction at a time, until the direction has `parents` (new in directions.json). Every accepted task starts **derive** assignments: offline (no collect skill, no WebFetch/WebSearch), on a copy of the task, the world it ran on and its report and transcript; a derived harness task always runs on its parent's frozen environment.
- `summary.md` reaches derive assignments only while it passes the copy check against the originals. Derived tasks keep the script copy checks; their review uses `review.required_derived`, without `not_a_variant`.
- The run's base images are approved for its Harbor tasks, rebuilt from their frozen context when missing, and exported with the tasks.
- Shared per run: `materials/` (collected material with sources) and `components/` (reusable pieces). Event `parent_accepted` tells the desk to read a new parent and the summary.
- A submission whose reference solution is another accepted task's is refused (the same work in other words); a direction keeps places for the parents it still wants; notes and guidance reach derive assignments only when they pass the copy check.
- An assignment ends by revisions, not by a clock: at most `assignments.max_revisions` (3) evaluated revisions, unscored ones free; one reminder to hand something in after `remind_minutes` (60); `backstop_minutes` (180) only stops a session that never ends.
- Claude Code sessions run live: `--input-format stream-json` with stdin held by a small relay (`agents/relay.py`) that passes on the host's messages while the session works; the desk's `tell`, reminders and warnings arrive at its next step instead of after its turn. A session whose process ended resumes with `--resume` and the next message.
- An evaluation `trajevo submit` starts is no descendant of the producer session on Windows either, so ending a session at its deadline never ends its evaluation. A session that will not stop keeps its place until it does.
### Design Rationale
- In the 2.2 banking validation (10 tasks, 227 minutes, all accepted) the three assignments that failed were cut by a clock while still improving, and no warning reached them because a session only heard messages between turns; revisions are what the agent-generation literature bounds (AutoEnvScaling: two revisions), and the clock remains only as a backstop.
- In the 2.1 validation run the host Paseo daemon ran out of memory three times or more; each crash cancelled every session's tool call, which the sessions read as the user declining, and 12 of 13 failed assignments ended that way. Its commands also took about 14 seconds each. Plain CLI processes have none of this.
- Every 2.1 assignment re-read the reference (over half of the model time) and designed a world from scratch. Environment synthesis work (AWM, EnvScaler, CompoWorld) and terminal-task work (Tmax, SWE-smith, RST) build the world once and derive many tasks cheaply; leakage is guarded where the reference is read, at the parent.
### Notes & Caveats
- Derive assignments are kept offline by the tools they are given and their instructions, not by a sandbox; the script copy check still runs on every derived task.
- `configs/local.yaml`: move `paseo.max_authors` and `paseo.poll_s` to `sessions.max_running` and `sessions.poll_s`; `assignments.fresh_share` and `fresh_minutes` are gone (see `configs/local.example.yaml`).

## [2.1.0] - 2026-11-08
Not compatible with 2.0 runs: start a new run; a 2.0 run cannot be continued, its files stay.
### Features
- Assignments replace one long session per direction. The supervisor hands out as many as the load allows (`trajevo load --producers`, default 8), given to the least served direction first and never more than a direction still needs. Each assignment is a fresh producer session that makes one task within a deadline (`assignments.*_minutes`) and ends when the task is accepted; at the deadline it is told to hand in what it has, and ended after a grace period.
- A pool of parents per direction: every accepted task joins it. Until a direction has one, its assignments start from nothing; afterwards `assignments.fresh_share` (0.3) stay fresh and the rest derive a harder or different task from a copy of the pool's least used task (its whole package, and on the harness track the environment it ran on), with the parent's report and solver transcript to read.
- Assignments share what they learn: `trajevo claim` (what a fresh task is about, so parallel assignments choose differently), `trajevo note` (lessons for later assignments) and the desk's `trajevo tell <run> <direction>` (guidance every later assignment reads, delivered to those at work). `trajevo tell <run> <assignment>` answers a blocked one, which gives its place up while it waits.
- A submission whose request (instruction, persona) mostly repeats another accepted task of the run is refused by script (`leakage.max_sibling_containment`); a task name belongs to the assignment that first handed it in.
- `trajevo check` also tries Harbor tasks: the reference and doing nothing as native jobs, uncounted.
- A direction whose assignments keep ending unfinished (`budget.unfinished_assignments`) pauses and the desk is told; its guidance or a new plan resumes it. `trajevo rewind` is gone.
### Design Rationale
- In the 2.0 validation run each direction's single session spent most of four hours waiting on the model with a context of about 117k tokens, and only two directions ran. Short, fresh sessions keep contexts small and let the load, not the number of directions, set the parallelism.
- Agents still build the tasks: AutoEnvScaling measured DeepSeek-V4-Flash at 89% valid environments as an agent that runs its own checks against 3.5% as a one-shot generator (the AWM way). Its curriculum of parents taken from the accepted pool is kept, with parents only from the run itself since originals may not be varied.
- Environments follow lineages instead of being shared per direction: a derived task copies its parent's environment, so parallel assignments never edit one another's world, and no environment ownership or versioning is needed.
### Notes & Caveats
- Each assignment creates a Paseo workspace under the desk's project; long runs list many of them.
- The duplicate check compares requests only; tests and seed data that a derived task inherits from its parent are expected to overlap.

## [2.0.0] - 2026-11-07
Not compatible with earlier runs: start a new run; a run of an earlier version cannot be continued, its files stay.
### Features
- The desk and producers are one kind of agent on the host: Paseo sessions with no tool restrictions that read the original material directly. The analysis, environment and author roles, author containers, the environment library and acceptance are gone.
- One boundary is wrapped: `trajevo submit`. It runs synchronously and prints the full report: the reference check (script), a judge review (only `behavior_in_task_description`, `behavior_in_tests` and `not_a_variant` reject; the judge sees the closest originals), reference, nop and solver, with the solver's transcript, tool calls and reasoning coverage. `trajevo check` is the unscored try.
- Every stage is kept on its own and appended to a hash-chained `ledger.jsonl`; submitting the same snapshot returns its verdict, an unscored stage continues where it stopped, and export, `status` and the supervisor count only verdicts that match the ledger. A kept verdict a crash left unrecorded is recorded when reused; one edited since is refused.
- `trajevo submit` freezes and checks in the foreground, then evaluates in a process of its own (`trajevo evaluate`) and waits for it: a producer command cut off or a session stopped loses nothing already bought, and submitting again attaches to the running evaluation.
- The harness track runs in one resident evaluation container per run (the runtime image, no per-environment Dockerfile). Each trial enters with `docker exec` as its own user and directory; keys reach only the runner on stdin; tests arrive after the solver for a verifier running as another user. The Harbor track keeps per-task containers and the configured solver harness.
- The harness calls the solver through the OpenAI format by default, and export keeps `reasoning_content` on assistant messages. Default model `deepseek-v4.1-flash-1017`.
- Directions are guidance: an id, title, free-text brief and count. Track, interaction, system prompt, tools, language and difficulty are the producer's, per task, adjusted from the reports. Taxonomy, small directions, quotas and difficulty floors are gone.
- The supervisor (`trajevo supervise`, started by `trajevo start`) only runs sessions: one producer per open direction up to the load, nudges, resumes after model failures, stops finished directions, follows changed directions. The desk sets the load (`trajevo load --producers --trials --harbor`) from the machine figures in `trajevo status`.
- MCP is replaced by the `trajevo` CLI and skills: `new`, `references`, `plan`, `start`, `status`, `events`, `tell`, `load`, `submit`, `check`, `done`, `blocked`, `stop`, `rewind`, `fork`, `wiki`. Skills: `trajevo-desk`, `task-texts`, `produce`, `harness-task`, `harbor-task`, `collect`.
### Design Rationale
- Every hand-over (analysis, redaction, environment, acceptance, author, relay) cost a launch and lost context, and fixed rules rejected most submissions. Leaving the agents' own work free and guarding only the evaluation keeps what matters: no leaked originals, verdicts that cannot be edited unnoticed, and full feedback.
- A resident container replaces per-trial containers for tool-only work: a trial needs a process, a user and a directory, not a machine, and Docker was the bottleneck under load.
- Variants of an original are caught by the judge with the nearest originals in view, since a script only sees copied text.
### Notes & Caveats
- Verdicts are not physically isolated from the agents; the ledger exposes edits but not a rewritten chain. Agents get only gateway tokens and by convention never read `configs/`.
- `configs/local.yaml`: rename `roles.author` to `roles.producer`, drop `roles.analysis`/`environment`, `planning`, `paseo.image/port/timeout_s`, `harbor.review*`, `harness.per_author` and `budget.revisions_per_task/submissions/analysis_retries/infrastructure_errors`; see `configs/local.example.yaml`.
- Run `trajevo setup` again: it refreshes the desk without MCP and no longer builds an author image.

## [1.5.0] - 2026-11-06
Not compatible with earlier runs: start a new run; a run of an earlier version cannot be continued.
### Features
- Two tracks. The self-built harness (`resources/harness/`, `harness/`) runs business-tool work, conversations and answers without Harbor; Harbor keeps work that needs a terminal, a file system or real software. Harbor's simulated user, the `final_answer` and `terminal_output` forms and their helpers are gone from the Harbor track.
- The harness: a plain tool-calling loop in the environment's container, with the direction's system prompt and only the environment's tools under their own names. `conversation` adds a simulated user whose tools only they have, recorded apart from the training data. No compaction: limits on tool calls, user turns and tool result size, and a context check before each call; a trial that outgrows its context is rejected with the reason. Reasoning stays in the history as the model sent it.
- Environment sessions build one package per harness direction (tools, state, seeding, state export, selftests). The host builds and tries it, the desk accepts it (`accept_environment`), and it becomes an immutable version in the project's library (`.trajevo/environments/`) that later runs can reuse. Authors then only write tasks on it, and can try them in their own container (`~/harness/check.py`).
- Directions replace free-text scenes (`plan_directions`): track, language, capabilities, cautions, sources, harness settings and small directions with caps. The host checks them against `taxonomy.json`, the analysis's grouping of the reference tasks: too narrow a direction or a small direction resting on too few tasks is refused, and so is a workflow that repeats one original.
- Tasks must add something: a small direction takes at most its cap, a task that repeats another of the run is refused, and a trajectory below its difficulty's tool-call floor does not count.
- The desk decides by itself: it plans, starts production (no `plan_sha256`), accepts environments and guides authors, reports afterwards and asks only before something irreversible. It keeps asking the analysis what it needs (`ask_analysis`), and sees the full reasons for a rejection instead of a one-line label.
- Authors and environment sessions no longer receive feedback.md, host paths or the taxonomy; they work from the direction.
### Design Rationale
- Harbor is built for terminal work in a container. Forcing conversations and tool-only work through it left a coding agent's prompt and tools in every trajectory, so neither benchmark-style shape could be produced. The runner has no dependencies and adds nothing a plain benchmark harness would not have.
- Authors asked for 50 to 80 tasks each wrote generators over ad-hoc environments. A fixed environment per direction, small directions with caps and a check for repeats put variety at the level of the plan, as AWM does with scenarios and AutoEnvScaling with assignments.
- A direction's granularity is judged from the reference's own distribution rather than by opinion. Difficulty is checked on the one solver trial there is; repeated sampling costs several times as much.
### Notes & Caveats
- Assignments driven by solver results are not part of this version: tasks follow the planned small directions.
- `configs/local.yaml` needs `roles.user.harness` other than `terminus-2`, which is no longer accepted.
- The environment image is built on the host from the accepted package, and `trajevo setup` must run again to rebuild the author image with the new `trajevo-task`.

## [1.4.7] - 2026-11-05
### Changes
- Analysis reports findings only. prepared.json holds `inputs` (each file or link read, as reference or business material) and `references`; feedback.md has fixed sections (Scope, Structure, Distribution, Interaction and grading, Capabilities, Failure evidence, Cautions). The host refuses scenes in it, missing sections and inputs the request does not name. A finished analysis is `analyzed`.
- The desk reviews the analysis (`revise_analysis` sends notes back to the same session and discards the result) and plans the scenes with the operator (`plan_scenes`): guidance, form (`final_answer`, `terminal_output`, `files`, `service_state`, `simulated_user`), count and the sources the author may collect from. The host validates them, checks them against the original tasks, registers each scene as an idea in the wiki, and the run becomes `prepared`.
- Authors collect their own materials: the operator's files a scene names are placed unchanged in the author's `sources/`. Simulated data must read like real business data.
- Authors can judge a task by the agent's final answer: `final_answer()` in the author-task skill returns its last reply (the reference's output for the oracle), for exact checks or a RewardKit judge.
- The desk's tools are no longer restricted; it may read and run what it needs to review an analysis.
- The analysis profiles each input with one script, and the task-texts helper is called by its full path.
- An author's shipped skills are refreshed whenever its container starts, so a continued author reads the current ones. The author-task skill says the reference solution must derive its answer and every checked fact must be asked for.
- The index of original texts that guards the wiki is reused until a run's reference texts change, so the desk's wiki and plan_scenes calls answer within the MCP time limit.
### Design Rationale
- An analysis that planned scenes decided forms and counts it could not know, built materials and answers, and turned a tool-calling benchmark into file tasks. Findings in fixed sections are what the desk and operator need to decide those.
## [1.4.6] - 2026-11-04
### Changes
- Authors revise a task until it passes: `budget.revisions_per_task` (default 5) bounds the revisions of one task after its first check, then the author designs a new one. `budget.submissions` becomes an optional overall cap (default none). Rejected reports say how many revisions are left.
- Each scene works to its share of the target. `request.json` tells the author its target, how many trajectories a task yields and how many accepted tasks it needs; once the scene has its share, its submissions are no longer evaluated and its author is told so and released without another turn. A scene that already has its share is not started.
- `export.max_tokens` is the solver's context window: Claude Code solvers compact at it (`CLAUDE_CODE_AUTO_COMPACT_WINDOW`, which an explicit solver env overrides), and export splits a run at compactions into several SFT records. Without a tokenizer nothing is dropped for its length any more; a tokenizer still checks segments.
- The gateway gives a streaming call 120 s for its first bytes; a silent relay gets a clean 502 instead of a 10-minute wait, and the harness retries.
- A desk conversation works on its own runs: `runs` marks which conversation started each run, and continuing, rewinding, stopping, producing or messaging another conversation's run needs `take_over`, which the desk passes only when the operator asked. `paseo.max_runs` (default 1) bounds the runs producing at once; analyses are not limited.
- `paseo.max_runs`, `budget.submissions` and `budget.revisions_per_task` may change when continuing a run.
- A project knowledge base for the desk and host analysis (`.trajevo/wiki/`). Analysis records the sources it read, scene directions (`idea:`), problems and lessons with typed edges through `trajevo wiki`, and may name the idea a scene tries (`"idea": "idea:<slug>"` in prepared.json). Pages, an index and a query pack of at most 2000 characters are regenerated from the log and from the runs, whose results (scenes, accepted and rejected tasks and why) the host reads from `run.json`; an idea's result follows them. The desk reads it with the `wiki` tool before planning; `runs` lists every run again, marking this conversation's.
- Wiki records that copy an original task of any run in the project are refused.
### Fixes
- Keep wiki drafts private until source preparation completes, and recheck published entries against current reference texts on every read/rebuild. Newly identified copies are omitted from shared pages; their private history remains available for correction.
- Serialize wiki mutations and rebuilds under one project lock, atomically replace existing pages, and remove only entries no longer safe to publish.
- Reserve a producing run's place before spawning its worker, so a second launch cannot slip through while the first worker has not saved its target. Failed or finished workers do not retain a place.
- Skip author startup for scenes allocated zero trajectories.
### Design Rationale
- A run-wide submission count made authors share a small pool: 32 for 12 scenes left each author two or three revisions. Bounding revisions per task keeps an author improving a promising task and moving on from a hopeless one, which is what costs money.
- Trajectories count complete solver runs; compaction splits training records, not the target. A byte limit dropped passed, paid trajectories long before Claude Code would have compacted them.
- Two desk conversations could continue each other's runs and two producing runs doubled the containers on one Docker engine. Other conversations' runs are experience rather than noise, so they reach the desk as analysis knowledge; acting on one still needs the operator.
- The wiki holds findings only: targets, budgets and other operator decisions change with each request and are asked for in the conversation. Authors keep their own notes, because analysis saw original tasks that must not reach them.
### Notes & Caveats
- Run `trajevo setup` to refresh the desk, and rebuild the gateway image (setup does) for the first-byte timeout.
- A configuration with an explicit `budget.submissions` keeps that cap; remove it to rely on per-task revisions.

## [1.4.5] - 2026-11-04
### Changes
- Start analysis from an actionable request and supplied materials. The desk uses the findings to recommend scope, tools, deliverables and difficulty; an unknown production target no longer blocks analysis.
- Require independently designed tasks. Reference questions must not become generation seeds through paraphrasing, translation, entity or number substitutions, reordered steps or difficulty changes. Analysis hands authors abstract business needs and capabilities, without per-question examples or reconstruction recipes.
### Fixes
- Reject obvious source-question text and long excerpts in author feedback and scene guidance when accepting analysis or continuing a prepared run. Add regression coverage for contaminated guidance and independent designs.
### Notes
- Source checks cannot establish semantic independence; passing them does not permit rewriting original questions. Authors may revise their own independent tasks and retain explicitly required business inputs.
- Run `trajevo setup` after upgrading to refresh the desk. Restart or continue runs with the new version to load the updated standing roles; existing model conversations retain their earlier context.

## [1.4.4] - 2026-11-04
### Features
- Ship the optional `task-audit` author skill: connect requirements to observable evidence, probe wrong answers and valid alternatives, check private tool state, and revise from actual verifier reports. Local hypotheses and host evaluation results stay distinct in author notes.
- Install the skill for Claude Code and Codex when creating or reattaching an author, including persistent homes from earlier versions. The standing author role points to it each turn; authors choose when it is useful.
### Fixes
- Wait for an author's final check-in turn to finish before releasing its place. Running turns, startup grace, permission waits and uncertain polls keep their place.
- Adopt all live author containers on resume. When `max_authors` is lowered, excess authors yield once idle and free of running evaluations, retaining queued messages; a failed container stop pauses production before another turn is sent.
- Pause an author after its model-service resume budget is exhausted, retaining pending reports and allowing other scenes to progress. `run_status.agents[].model_error_exhausted` identifies it; explicit continue resets the budget, slot rotation does not.
### Notes
- Existing run formats and task acceptance rules are unchanged. New skills reach an author on its next start/continue; a live production process keeps the code it already loaded.

## [1.4.3] - 2026-11-04
### Features
- `paseo.max_authors` (default 4) bounds the author containers running at once. Other scenes wait in plan order; when one is waiting, a finished author (declared done or blocked, or out of check-ins, with no evaluation or message pending) is stopped to give its place, and a later message for it starts it again.
- `harbor.concurrency` (default 2) now limits evaluations per author instead of per run, so each author has at most that many Harbor environments at once and a run at most `max_authors × concurrency`.
- Both may change when continuing a run, like the time limits.
- An author whose Paseo answers too slowly is asked again next round instead of ending the run; only 10 rounds in a row stop it. A message whose sending timed out counts as sent, as before, and is not repeated. Seen: a 12-author run on a busy Docker engine ended as `interrupted` on one `docker exec` timeout.
- A finished run stops its author containers and keeps them: continuing starts the same containers and sessions. The run's gateway and what Harbor's trials left (containers, networks, built images) are still removed; the run's network stays while stopped authors are attached to it.
### Design Rationale
- Every scene started its author at once, so a 12-scene plan ran 12 containers of 0.4 to 0.7 GB next to the trial environments on an 8 GB Docker engine. A finished author is stopped only when another scene needs its place, so plans within the limit behave as before.
### Notes & Caveats
- Stopped author containers of runs that are no longer needed stay until removed (`docker rm` by the `trajevo.run` label, or `trajevo stop` followed by `docker rm`).
- The desk role check's message no longer mentions permission prompts.

## [1.4.2] - 2026-11-04
### Features
- The desk follows the configuration whichever provider a conversation uses. `trajevo setup` writes the desk's gateway into the desk directory's project settings, so a plain Claude conversation there also goes through the gateway, which pins `roles.desk.model`; and it marks the directory as trusted in the operator's Claude state (`projects.<dir>.hasTrustDialogAccepted`, nothing else), so the directory's allow rules apply.
- No desk tool shows a permission prompt any more, paid ones included: the desk agrees with the operator in the conversation, `start_production` still needs the shown `plan_sha256`, and budgets bound spending. Built-in tools stay denied.
### Design Rationale
- A permission prompt on every paid step interrupted a flow the operator had already agreed to in the conversation; the desk cannot act outside its tools, so the prompts guarded nothing a rule could not. Analysis and authors keep running in bypass mode; whatever Claude Code itself still asks about is the only pause.
- Paseo picks a provider per conversation, defaults to Claude and has no per-project default, so settings tied to the "TrajEvo" provider silently did not apply: the conversation used the operator's own Claude model and every tool asked.
### Notes & Caveats
- Run `trajevo setup` once after upgrading. A conversation already open keeps its model until it restarts; start a new one, because history from another model may not carry over.
- Paseo's composer shows the model name it asks for; a plain Claude conversation here may show a Claude model while the gateway serves `roles.desk.model`.

## [1.4.1] - 2026-11-04
### Features
- An agent whose turn a failed model call ended is asked to continue (`resume` message) instead of being judged: the analysis's output is not validated and no fix attempt is used, and an author is not checked in on. The host tells the two cases apart from the gateway's record of the agent's last model call; it resumes at most 3 times in a row per agent and host process.
- Gateway records of refused calls keep the upstream's error text (`response.raw`), and a streamed call is recorded before the client sees its end.
- The gateway sends a request again, at most 3 times and before the client sees anything, when a relay refuses it in a way that depends on the route it picked: `reasoning_content` / `content[].thinking` "must be passed back". Each refused attempt is recorded with `retried: true`; any other 400 goes straight to the client.
- The desk's long-running gateway is replaced when its image was rebuilt, on the same port.
### Design Rationale
- Claude Code and Codex retry transient failures themselves and end the turn only when a call fails for good, so an idle agent whose last recorded call failed was stopped, not done. Seen in practice: a provider in thinking mode intermittently refused requests with 400 "reasoning_content must be passed back", and each refusal used one of the analysis's two fix attempts.
- A refused request produced nothing, so sending it again buys nothing twice, and a relay picks a route per call, so the same bytes are often served the next time. Converting requests to another API format was rejected as far more machinery for the same effect.
- Recording before the stream ends removes the race in which the host could see the agent idle before the failing call was logged.
### Notes & Caveats
- The resume counter starts again with each `trajevo start`; a failure already answered is never answered twice.
- Rebuild the gateway image with `trajevo setup` to get the new recording; until then failures are still detected, only without the error text.

## [1.4.0] - 2026-11-04
### Features
- The desk is a Paseo project, `trajevo-desk`. `trajevo setup` prepares its directory (`desk.home`, default `~/.trajevo/desk`, outside any git repository), starts its model gateway and registers the "TrajEvo" provider and the project in the host Paseo. Every workspace of the project is a separate desk conversation; nothing has to run in a terminal.
- The desk calls its model through its own gateway, which keeps running across reboots on a fixed port. Changing `roles.desk.model` takes effect in the next new conversation (its tool server restarts the gateway with the current configuration) or at once with `trajevo setup`.
- Each run records the conversation that started or continued it (`run.json` `desk`). The run's own `trajevo start` process writes its events to `runs/<run>/events.jsonl` and, once that conversation can take a message, tells it; `events` returns only that conversation's events, once.
- An analysis started from the desk is a workspace of the desk project named `<run> · 分析`, so each run's analysis is recognisable in Paseo; its directory is `work/<run>-analysis`.
- `trajevo` without a command prints and opens the desk's first workspace.
- `uv.lock` is committed.
### Design Rationale
- Events come from the process that works on the run, so a desk needs no watcher of its own. Each event names the conversation it was recorded for, so a run that changes hands never shows one conversation the other's events. The journal is the only record: a notice is derived from the events not yet announced or read, and one whose sending failed or was cut off is sent again (a repeated notice costs a short desk turn; a lost one could leave an author's question unanswered).
- The process records the last change while it still holds the run, then frees it (`launch.json` `running: false`) and only announces what is recorded, so the desk can continue the run at once and two processes never record the same change. It stops waiting when the conversation is deleted or archived, when a later process for the same conversation takes the run over, or after a day; the desk fetches the journal when the operator returns.
- Paseo forces a child agent into its parent's directory, so the analysis is not a child of the desk conversation but its own workspace under the desk project.
- The provider and the desk's Claude configuration directory carry the rules: Claude Code ignores a project's allow rules until a directory is trusted, so allow, ask and deny live in the user settings of the desk's own `CLAUDE_CONFIG_DIR`, and the desk directory's project settings keep deny and ask as a fallback for a plain Claude session opened there.
### Removed
- The foreground desk process (`trajevo desk`, its watcher, `desk.lock`, the welcome message) and `.trajevo/desk/` in the project, including `operator-env.json`: the provider changes no home directory, so runs launched by the tools already see the operator's Paseo and Docker.
### Notes & Caveats
- `trajevo setup` rewrites only the `trajevo` provider in Paseo's `config.json`, keeps the previous file as `config.json.bak` and runs `paseo reload`; the daemon is not restarted.
- The provider's environment holds the desk's gateway token, which reaches only that gateway; upstream keys stay in the gateway configuration.
- A conversation that was closed in Paseo is woken by the next notice.
- The desk's gateway serves only the desk role and keeps one host port across restarts; changing another role's settings never restarts it. A gateway an earlier version published on a random port is recreated on the port the provider names.
- One desk serves one project, and one desk owns the `trajevo` provider: `trajevo setup` refuses to rebind a desk to another project or to take the provider from another existing desk.
- Paseo starts Claude conversations in auto mode, whose classifier would answer permission prompts; the desk's settings disable auto mode (and bypass), and Paseo's own agent tools are disabled for the provider.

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
