# TrajEvo

[中文](README.md)

TrajEvo turns "what training data, based on which material" into verified agent trajectories: a
desk agent understands the request and plans directions, producer sessions write tasks,
`trajevo submit` reviews and solves them in isolation, and the accepted trajectories are exported
for training. Any input material works.

There are two tracks, chosen by the producer per task:
- **The self-built harness** (business tool calling, conversations with a simulated user): the
  solving agent has only a system prompt and business tools, so the trajectory has that shape. The
  environment is the producer's MCP tool servers and business state, run in the run's evaluation
  container.
- **Harbor** (tasks that need a terminal, files or real software): solved by the configured harness
  (Claude Code, Codex, ...); Harbor runs each task's containers, reference, nop and verifier.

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
can each use their own model and endpoint; desk and producers run Claude Code (or Codex), the
harness solver and simulated user use the model alone, through the OpenAI format by default so
trajectories carry the reasoning. See [configs](configs/README.md).

## Use: talk to the desk

Open Paseo and start a conversation in the `trajevo-desk` project (`trajevo` prints and opens it).
Say what data you want, from which material, and how much. The desk then works on its own:

1. **Understands the request**: reads the material you named (a subagent for a large corpus): the
   kind of work, the interaction, the tools, how success is judged, the distribution.
2. **Creates the run**: `trajevo new` records the request and inputs; the task-texts skill writes
   the original tasks as reference texts and `trajevo references` freezes them; `trajevo plan` sets
   the directions: a free-text brief per direction (what to read, what to make, what to train, what
   to watch out for), a count and how many parent tasks (`parents`).
3. **Produces**: `trajevo start` starts the supervisor, which hands out assignments: each is a
   fresh session (Claude Code or Codex run as CLI processes on the host, without Paseo, followed on
   `trajevo web`) that makes one task with up to three evaluated revisions, as many at once as the load
   allows; messages from the desk and the host reach a Claude Code session while it works.
   - A **build** assignment reads the material like the desk and may collect more; it builds or
     extends the direction's world (the harness environment, or a Harbor base image with its
     material), writes `summary.md` (what the reference is like, checked against the originals)
     and makes one parent task. One runs per direction at a time, until the direction has its parents.
   - Each accepted task starts **derive** assignments: offline (no network tools, no reference)
     they copy it and the world it ran on, which they may not change, and make a harder or
     different task.
   A producer decides the track, the interaction, the system prompt, the tools and the difficulty,
   tries its task with `trajevo check` and submits it with `trajevo submit`; the session ends when
   the task is accepted.
4. **Evaluates**: every submission is checked against the originals (a copy is refused by script)
   and against the run's accepted tasks (a request that mostly repeats one is refused), reviewed by a judge (only "the verifier's demands follow from the description", "the checks are
   decisive" and, for parent tasks, "not a variant of an original" reject; the rest is feedback; the judge sees the
   closest originals), then the reference, doing nothing and the solver run. The report, with the
   solver's full transcript, goes straight back to the producer, which revises or raises the
   difficulty.
5. **Adjusts**: progress, new parent tasks, finished directions, blocked assignments, paused directions (several
   assignments in a row without an accepted task) and the run's end are pushed to the desk
   conversation that started it. The desk samples new trajectories, guides a direction or answers
   an assignment (`trajevo tell`), changes directions (`trajevo plan`) and the load (`trajevo load`).
   You can step in at any time.

The desk asks you only before deleting or cleaning up. It and build assignments have no tool
restrictions (derive assignments have no network tools), but by convention never read the keys in the configuration, never edit a run's
verdicts and never touch other Docker containers or Paseo sessions; verdicts are also checked
against a hash-chained ledger (below).

`trajevo web` opens a read-only progress page, with each assignment's session as it runs.

## Commands

```bash
trajevo new <run> --prompt "<request>" --input <path> ...
trajevo references <run> --texts runs/<run>/references/texts --reason "<what they are>"   # or --none --reason
trajevo plan <run> directions.json           # [{"id", "title", "brief", "count", "parents"}], also while it runs
trajevo start <run>                          # start or continue
trajevo status [<run>]                       # directions, sessions, recent verdicts, machine load, usage
trajevo events                               # this conversation's unread events
trajevo tell <run> <direction|assignment> "<message>"   # wakes a stopped run
trajevo load <run> --producers N --trials N --harbor N
trajevo submit tasks/<name>                  # producer: evaluates and prints the full report
trajevo check tasks/<name>                   # unscored try (both tracks); --environment environment runs its selftests
trajevo claim "<what>" / trajevo note "<lesson>"   # producer: claim a topic / share what it learned
trajevo base build                           # build assignment: the direction's base/ as the run's Harbor base image
trajevo done "<why>" / trajevo blocked "<question>"
trajevo stop <run> / trajevo fork <run> <new>
trajevo wiki show | trajevo wiki lesson <slug> --statement "..."
```

One supervisor works on a run at a time; `paseo.max_runs` bounds the runs producing at once.
Changing models or endpoints needs a `fork`; limits (load, time, budget) can change any time.

## Evaluation without buying twice

- **Harness track**: one resident evaluation container per run (the runtime image). Each trial
  enters it with `docker exec` and runs as its own user in its own directory; the environment and
  seed arrive as a tar, the model keys only on the runner's standard input, out of reach of the
  environment's processes. The tests arrive after the run, for a verifier running as another user.
  `trajevo load --trials` sets how many run at once.
- **Harbor track**: each task gets its own containers, the Harbor way; any `harbor lint` finding
  refuses it; `--harbor` sets the concurrency.
- Every stage (review, reference, nop, each solver attempt) is kept on its own; submitting the same
  snapshot again returns the earlier verdict, an unscored stage continues where it stopped, and a
  finished solver run is only verified again. Failing services are retried with backoff; if they
  still fail the report says "unscored" and submitting again continues it.
- Every verdict is appended to the run's `ledger.jsonl` hash chain; export and `status` recheck it,
  and an edited verdict is not counted.

## Output

```text
runs/<run>/
  run.json, directions.json, load.json, references/
  work/<direction>/        the direction's world (environment/ or base/), summary.md, notes.md, claims.md,
                           guidance.md; one <assignment>/ each: assignment.md, CLAUDE.md, tasks/, and for a
                           derived one environment/ (a copy) and parent/
  materials/, components/  material build assignments collected (with sources) and reusable pieces
  bases/<digest>/          frozen Harbor base image build contexts
  tasks/<revision>/, environments/<digest>/   frozen snapshots
  submissions/<revision>.json, evaluations/<revision>/   verdicts, evidence, reports, solver transcripts
  ledger.jsonl, events.jsonl
  private/                 keys, session homes, raw model records: never share
  export/                  sft.jsonl, trajectories.jsonl, rollouts.jsonl, tasks/, environments/, summary.json
```

Each `sft.jsonl` line has `messages` (OpenAI format, assistant messages with `reasoning_content`)
and `tools`; `meta` records the direction, track, environment and tool calls. A task counts once,
by its latest accepted revision. Training context comes from the gateway's records, never rewritten.

## Development

```bash
uv sync --extra dev
uv run python -m pytest -q
```
