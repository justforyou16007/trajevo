# Changelog

## Versioning

TrajEvo is numbered from 1.0.0. The versions before it (0.6 – 2.10.1) were test versions; their notes
are in [docs/history/changelog-test.md](docs/history/changelog-test.md) and their numbers mean
nothing here.

- **Major**: the run format or the library format changes (a run made before cannot be continued),
  or a configuration must be edited to load.
- **Minor**: new features, settings, commands or export files; earlier runs continue.
- **Patch**: fixes, skill and prompt changes, documentation, refactoring, small page changes.

The run format (`RUN_FORMAT`, `format` in `run.json`) and the library format (`LIBRARY_FORMAT`, in
each library item's `item.json`) are numbered on their own, and every release names both
([docs/internals.md](docs/internals.md), section 14). A change that raises neither must let earlier
runs continue: new fields and files may be missing, new settings have defaults (filled in when a
run's recorded configuration is compared), and a test shows an earlier run continuing.

Changes gather under `[Unreleased]`; a release is one `Release X.Y.Z` commit, tagged `vX.Y.Z`.

## [Unreleased]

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
