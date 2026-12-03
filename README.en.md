# TrajEvo

[中文](README.md)

TrajEvo turns "what training data, based on which material" into verified agent trajectories: a
desk agent understands the request and plans directions, producer sessions write tasks,
`trajevo submit` reviews and solves them in isolation, and the accepted trajectories are exported
for training. Any input material works.

There are two tracks, chosen by what the data should teach:
- **The self-built harness** (calling one domain's tools well: choosing the tool, exact arguments,
  chains, reading before writing, recovering from errors, keeping to a policy, asking the
  customer): the solving agent has only a system prompt and business tools, no terminal or files,
  and its long context is never compacted, so its tasks are hard in tool use and fit one
  conversation. The environment is the producer's MCP tool servers and business state, run in the
  run's evaluation container.
- **Harbor** (tasks that need a terminal, files, real software or a long horizon): solved by the
  configured harness (Claude Code, Codex, ...); Harbor runs each task's containers, reference, nop
  and verifier.

| Document | Scope |
| --- | --- |
| [docs/workflow.md](docs/workflow.md) | End-to-end flow, harness & Harbor tracks, exports, and scheduling rules (Chinese) |
| [docs/architecture.md](docs/architecture.md) | Module boundaries, supervisor scheduling, and file ownership (Chinese) |
| [docs/environments.md](docs/environments.md) | Container isolation, harness environments, and Harbor base images (Chinese) |
| [docs/kernel.md](docs/kernel.md) | AscendC operator generation track: configuration, CANN Bench suites, self-test skill, and judging (Chinese) |
| [docs/internals.md](docs/internals.md) | Processes, locks/slots, gateway delta storage, ledger, leakage checks, trajectory rebuilding, and formats (Chinese) |
| [docs/repository-layout.md](docs/repository-layout.md) | Source tree layout, resume/fork/archive, and session threads (Chinese) |
| [configs/README.md](configs/README.md) | Configuration fields and live-adjustable settings (Chinese) |

## Install and configure

Python 3.11+, uv, a Linux Docker engine (Docker Desktop on Windows), and Paseo CLI and Claude Code
on the host.

```bash
uv tool install harbor==0.25.0
uv tool install .
cp configs/local.example.yaml configs/local.yaml
```

Fill in the model endpoint and key in `configs/local.yaml`, then once in the project directory:

```bash
trajevo setup
```

It builds the runtime and gateway images and prepares the desk in the host Paseo: the desk directory
`desk.home` (default `~/.trajevo/desk`, outside any git repository), the desk's own resident model
gateway, a "TrajEvo" provider (written to Paseo's `config.json`, the original kept as
`config.json.bak`, then `paseo reload` without restarting the daemon), the `trajevo-desk` project
and a first workspace, and a trust entry for the desk directory in `~/.claude.json`. Run it again
after upgrading TrajEvo or changing `desk.*` or `paseo.command/home`.

The default model is `deepseek-v4.1-flash-1017`. The desk, producer, solver, user and judge roles
can each use their own model and endpoint; the solver is the run's model, whose tries are the data; desk and producers run Claude Code (or Codex), the
harness solver and simulated user use the model alone, through the OpenAI format by default so
trajectories carry the reasoning. See [configs](configs/README.md).

## Use: talk to the desk

```mermaid
flowchart TD
    U([You]) -->|request and material| D[Desk<br/>Claude Code in Paseo]
    W[(Wiki and library<br/>.trajevo/)] -.->|what earlier runs learned and made| D
    D -->|new / references / plan / start| S[Supervisor<br/>hands out assignments by load and share]
    S --> B[build assignment<br/>reads the reference, builds the world, makes a parent task]
    S --> V[derive assignment<br/>offline, a new task from an accepted one]
    S --> R[salvage assignment<br/>offline, rescues an oracle-passing unfinished task]
    S --> A[adopt assignment<br/>offline, brings in a seed from the library]
    B -->|trajevo submit| E{Evaluation<br/>copy checks · review · reference · nop · the model's N tries}
    V -->|trajevo submit| E
    R -->|trajevo submit| E
    A -->|trajevo submit| E
    E -->|refused: report and transcript| B
    E -->|refused: report and transcript| V
    E -->|accepted| P[(Direction's pool)]
    P -->|parents| V
    P --> X[Export<br/>sft.jsonl · trajectories.jsonl · manifest.json]
    S -->|run report every 30 min · events| D
    D -->|load / plan / tell| S
    X -->|when the run ends| W
```

Open Paseo and start a conversation in the `trajevo-desk` project (`trajevo` prints and opens it).
Say what data you want, from which material, and how much. The desk then works on its own:

1. **Understands the request**: reads the wiki (what earlier runs learned) and the project library
   (what they made, below) first; then the material you named (a subagent for a large corpus): the
   kind of work, the interaction, the tools, how success is judged, the distribution. Its analysis
   goes to `references/analysis.md`. It does not finish the analysis first: once one direction is
   clear it starts it, and adds directions while the first ones produce.
2. **Creates the run**: `trajevo new` records the request and inputs; the task-texts skill writes
   the original tasks as reference texts (or the library's texts of the same material are used) and
   `trajevo references` freezes them; `trajevo plan` sets the run's `target` and the directions: a
   free-text brief per direction (what to read, what to make, what to train, what to watch out for),
   its share of the target (`count`), optionally how far past it it may go (`cap`, twice the share
   by default), how many parent tasks at least (`parents`), and optionally where to start in the
   library: a `world` of an earlier run, `seeds`, accepted tasks of earlier runs as parents, and
   `reuse`, accepted tasks of earlier runs (or every task of a library world) tried again as they are.
3. **Produces**: `trajevo start` starts the supervisor, which hands out assignments: each is a
   fresh session (Claude Code or Codex run as CLI processes on the host, without Paseo, followed on
   `trajevo web`) that makes one task with up to three evaluated revisions (when they are used up the session waits,
    its place free, and the desk grants the same session one more or ends it; without a word a near
    miss goes on once and the rest end), as many at once as the load
   allows; messages from the desk and the host reach a Claude Code session while it works.
   - A **build** assignment reads the material like the desk and may collect more; it builds or
     extends the direction's world (the harness environment, or a Harbor base image with its
     material), writes `summary.md` (what the reference is like, checked against the originals)
     and makes one parent task. One runs per direction at a time: while it has fewer parents than
     it wants (outside the final 5% tail of the run target, with room for descendants), while it
     has nothing to derive from, and when its derivations stop working.
   - Each accepted task starts **derive** assignments at once, beside the direction's next build,
     several from one task when places allow; parent choice balances width and depth (avoiding
     linear chains) and caps each root parent family at `assignments.max_family_descendants`
     descendants across all depths (default 5) to protect diversity. Their workspace carries the
     parent's files, tools, `parent/solver-summary.md`, `parent/world-index.md` and
     `parent/tool-examples.md`. Offline (no network tools, no reference) they copy the task and its
     frozen world (which they may not change) and make structured incremental changes into a harder
     or different task. On the harness track, a warm Claude Code derive session whose context stays
     light can directly reuse its live process for up to `assignments.tasks_per_session` tasks
     (default 2) on the same frozen environment. They name the tool-use skill they add; their page
     lists the tools no accepted task uses yet.
   - A **salvage** assignment automatically rescues an earlier unfinished `build`/`derive` task
     whose last rejected revision already passed `oracle` (and failed `nop` with clean copy checks),
     using a short fresh-context offline session (`salvage_backstop_minutes` 60,
     `salvage_max_revisions` 2) that fixes the task in place under the same name.
   - Each seed gets an **adopt** assignment: offline, it hands the seed and its environment in
     again, evaluated in full, changing only what the evaluation asks for. Accepted, it is a parent to derive from; it
     is neither counted among the run's tasks nor exported.
   - A **reused** task (`reuse`) needs no session: the supervisor hands the library task in as it
     is, evaluated like any other, then tried by the run's model. Accepted, it counts, is exported
     and is a parent to derive from; one the review rejects, or whose reference no longer passes,
     no longer holds up under this TrajEvo.
   - **Places follow what works**: directions below their share first, then those that can take
     more. A direction whose derive assignments keep failing is saturated (its derives wait while a
     build makes a new parent); one whose builds keep failing is paused for the desk. What they
     leave goes to the directions that produce, until the run has its target.
   A producer decides the interaction, the system prompt, the tools and the difficulty, tries its
   task with `trajevo check` and submits it with `trajevo submit`; the session ends when the task
   is accepted.
4. **Evaluates**: every submission is checked against the originals (a copy is refused by script)
   and against the accepted tasks of this run and of earlier runs in the library (the same reference solution, or a request that mostly repeats one, is refused), reviewed by a judge (only "the verifier's demands follow from the description", "the checks are
   decisive" and, for parent tasks, "not a variant of an original" reject; the rest, such as "fits
   the track", is feedback; the judge sees the
   closest originals), then the reference, doing nothing and the run's model (`attempts` tries, at
   once). The report, with every try's full transcript, goes straight back to the producer, which
   revises or raises the difficulty.
5. **Steers**: every 30 minutes of production (`desk.review_minutes`) the run sends the desk a
   report: each direction's accepted and rejected tasks in the interval and why, saturated or
   paused directions, how many assignments wait for a place, those waiting for its decision; and
   the machine as measured: free memory and commit room, what the producer sessions hold, the CPU,
   the programs holding the most memory, the trials, each role's model calls that succeeded and
   unscored submissions. New parent tasks, saturated and paused directions, seeds
   that could not come in, blocked assignments and the run's end come as events of their own. The
   desk sets the load from it (`trajevo load`: its job), moves shares or adds and drops directions
   (`trajevo plan`), and guides a direction or answers an assignment (`trajevo tell`).
   You can step in at any time.
6. **Keeps what it made**: when a run ends the host adds its reference texts, the desk's analysis,
   the plan and how each direction fared, the worlds and the accepted tasks to the project library
   `.trajevo/library/`; the desk notes items and retires what should not be reused (nothing is
   deleted). A similar request later starts from there; to start from scratch, tell the desk.

The desk asks you only before deleting or cleaning up. It and build assignments have no tool
restrictions (derive and adopt assignments have no network tools), but by convention never read the keys in the configuration, never edit a run's
verdicts and never touch other Docker containers or Paseo sessions; verdicts are also checked
against a hash-chained ledger (below).

`trajevo web` opens a read-only progress page (http://127.0.0.1:8787 by default):
- **Overview**: accepted tasks against the target (with the trajectories exported), assignments at work
  against the load, the pace (the last two hours, the average, and the time left at the recent pace), the time so far;
  each direction's share, cap, parents, live work, rejections and whether it is saturated or paused;
  data profile cards (`directions → environments → tasks → records`) with median, mean, p90, peak (`max`) and histograms;
  the latest run report.
- **Tasks and sessions**: each direction's tasks as a tree, a derived task under its parent, with a fixed header offering
  "running only", "accepted only", and default-checked "hide cancelled" filters; a task shows each revision's verdict and why it was refused, its session's
  transcript (including reused host sessions) and its messages.
- **Training data and files**: the exported training data (`sft.jsonl`, `trajectories.jsonl` and more, each
  explained), and the run's directory to browse, each folder saying what it holds and what kind it is
  (reference, evidence, logs; never `private/`).
- **Supervisor log**: when each assignment started, what it derives from, when and why it ended,
  assignments waiting for the desk, and errors of scheduling and export; optionally errors only.

## Commands

```bash
trajevo new <run> --prompt "<request>" --input <path> ...
trajevo references <run> --texts runs/<run>/references/texts --reason "<what they are>"   # or --none --reason
trajevo plan <run> plan.json                 # {"target", "directions": [{"id", "title", "brief", "count", "cap", "parents", "world", "seeds", "reuse"}]}, also while it runs
trajevo start <run>                          # start or continue
trajevo status [<run>]                       # target, directions, saturation, tool coverage, places wanted, sessions, verdicts, machine, usage
trajevo events                               # this conversation's unread events
trajevo tell <run> <direction|assignment> "<message>"   # wakes a stopped run; to one waiting for a decision: one revision more
trajevo end <run> <assignment> --reason "<why>" [--drop-parent]   # end an assignment (and derivation from its parent)
trajevo load <run> --producers N --trials N --harbor N
trajevo submit tasks/<name>                  # producer: evaluates and prints the full report
trajevo check tasks/<name> [--replay-only|--ablate]   # unscored try (fast replay+nop by default; --ablate runs concurrent ablation); --environment environment runs selftests
trajevo claim "<what>" / trajevo claim --check "<idea>" / trajevo note "<lesson>"   # claim a topic / check existing claims / share a lesson
trajevo base build                           # build assignment: the direction's base/ as the run's Harbor base image
trajevo done "<why>" / trajevo blocked "<question>"
trajevo stop <run> / trajevo fork <run> <new>
trajevo archive <run>                        # compress ended assignments' session events, drop their homes; the whole run once ended
trajevo merge <name> <run> <run> ...         # several runs' exports as one dataset in exports/<name>/, repeats across runs left out
trajevo wiki show | trajevo wiki lesson <slug> --statement "..."
trajevo library [list|show <id>|add <run>|add-world <dir> <name>|note <id> "<note>"|retire <id> "<why>"]   # the project library
```

One supervisor works on a run at a time; `paseo.max_runs` bounds the runs producing at once.
Changing models or endpoints needs a `fork`; limits (load, time, budget) can change any time.

## Evaluation: isolation, kept stages and resuming

- **Harness track**: one resident evaluation container per run (the runtime image). Each trial
  enters it with `docker exec` and runs as its own user in its own directory; the environment and
  seed arrive as a tar, the model keys only on the runner's standard input, out of reach of the
  environment's processes. The tests arrive after the run, for a verifier running as another user.
  `trajevo load --trials` sets how many run at once.
- **Harbor track**: each task gets its own containers, the Harbor way; any `harbor lint` finding
  refuses it; `--harbor` sets the concurrency.
- Every stage (review, reference, nop, each of the model's tries) is kept on its own, and one
  that reached a verdict is never run again: submitting the same snapshot returns the earlier
  verdict, an unscored stage continues where it stopped, and a finished try is only verified again. Failing services are retried with backoff; if they
  still fail the report says "unscored" and submitting again continues it.
- Every verdict is appended to the run's `evidence/ledger.jsonl` hash chain; counting and `status` check the
  chain, each use of a verdict checks its file, and the final export checks every file: an edited verdict is
  not exported.

## Output

A run's directory is grouped by what each part is for (who writes and reads each folder, whether
export uses it and whether it may be shared: [docs/internals.md](docs/internals.md), section 2):

```text
runs/<run>/
  run.json        the run's state: format, request, configuration, assignments, sessions
  plan/           the desk's plan: directions.json (directions and shares), target.json, load.json
  references/     [reference] the original tasks (texts/), scope.json, the desk's analysis.md
  shared/         [reference] materials/ build assignments collected (with sources.md), reusable components/
  work/           [reference] <direction>/: its world (environment/ or base/), summary.md, notes.md, claims.md,
                  guidance.md; <direction>/<assignment>/: assignment.md, CLAUDE.md, tasks/, and for a derived one
                  environment/ (a copy) and parent/, for an adopted one environment/ (its own) and earlier/
  evidence/       [evidence, never changed once written] frozen tasks/, environments/, bases/; submissions/;
                  evaluations/ (each stage, reports, solver transcripts); model-calls/ of solvers,
                  simulated users and judges; ledger.jsonl
  export/         sft.jsonl, trajectories.jsonl, rollouts.jsonl, tasks/, environments/, bases/ (those used),
                  summary.json, manifest.json (written last: version, run format, configuration hash, harness and
                  runtime image, size and hash of every file; without it the export is still being written)
  logs/           [logs] supervisor.log, events.jsonl (for the desk), threads/, sessions/ (session events),
                  model-calls/ of producer sessions, jobs/ (evaluation and Harbor job logs), failed-trials/,
                  builds/, checks/, usage.json
  private/        gateway tokens and configuration, session homes and environments, process records, slots,
                  locks: never share
```

Each `sft.jsonl` line has `messages` (OpenAI format, assistant messages with `reasoning_content`)
and `tools`; `meta` records the direction, track, environment, tool calls, how the text divides
(`sizes`) and, where the recording tells, the turns holding a failed tool call (`failed_call_turns`,
for a trainer that leaves them out of the loss), and the reasoning effort the task asked of the model
(`reasoning_effort`, chosen by its producer in `task.json`; null is the model's default). There is one
model: the run's (`roles.solver`) tries each task `attempts` times, and every try that passes is a record of its own (several of one
task: train fewer epochs). Its pass rate is the task's difficulty (`pass_rate`); `counted` says
whether the task counts towards its share (with a `difficulty` threshold, a task found too easy is
exported but not counted). A task counts once,
by its latest accepted revision; a seed is not exported (it belongs to the run that made it). The
export holds only the tasks and environments its records use. Training context comes from the
gateway's records, never rewritten.

The project library is `.trajevo/library/` in the project: `references/<sha16>/` (the original
texts, each run's analysis in `analyses/`, its plan and results in `plans/`),
`worlds/<run>--<direction>/` (the world's environment or base image, with summary.md and notes.md),
`tasks/<revision>/` (an accepted task with its report and transcript), `environments/` and
`bases/`. Each item's `item.json` records the run it came from, the TrajEvo version and its library format;
an item of another format is not used.

Versions follow the rules at the top of the [CHANGELOG](CHANGELOG.md), from 1.0.0. The run format
and the library format are numbered on their own; a run of another format cannot be continued
([docs/internals.md](docs/internals.md), section 14).

## Development

```bash
uv sync --extra dev
uv run python -m pytest -q
```

`examples/` holds complete tasks of both tracks (a harness environment with two tasks, three Harbor
tasks) that `trajevo check` can try; see `examples/README.md`.
