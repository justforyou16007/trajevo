---
name: exec-local
description: Example execution side for TrajEvo handoffs - runs one task on this machine with claude-code behind the recording gateway, installs the task's skills, starts its MCP servers through the harness, drives the simulated user for multi-turn tasks, and returns gateway.jsonl / workspace / result.json. Use it as the executor command for local runs, or as the template when writing the skill for another execution environment (containers, Harbor-style sandboxes, remote clusters).
---

# exec-local

TrajEvo does not run tasks itself. For every attempt it calls `executor.command` with a handoff
dir (`{handoff}`) and an empty result dir (`{out}`), plus `{harness}`, `{model}`,
`{handoff_id}` and `{attempt}`, then reads back:

| file | content |
|---|---|
| `gateway.jsonl` | every model call, logged by `scripts/gateway.py` (kind `agent` = harness, `sim` = simulated user) |
| `workspace/` | the agent's working directory after the run |
| `result.json` | `{"status": "ok"\|"timeout"\|"error", "agent": str, "turns": int, "done": bool, "workdir": str, "error"?: str}` |

`status`: `error` means the run did not complete. TrajEvo looks at the gateway log: if the
model rejected the agent's own last request (e.g. a prompt longer than the context) the attempt
counts as failed (`agent_error`); otherwise (harness crash, serving outage, bad handoff) it is
re-run. `timeout` means the agent ran out of its time budget: a failed attempt. `done`
(multi-turn) is whether the simulated user ended the dialogue.

## The handoff

`handoff.json` lists the components; each says where it goes or how it is started:

| component | what the execution side does |
|---|---|
| `instruction.md` | the first user turn, sent verbatim |
| `workspace/` | copy as is to `<prefix>/<workdir_name>/`; that is the agent's working directory (`prefix` is yours) |
| `Dockerfile` (optional) | build the runtime from it (packages, tools); it never contains task files |
| `skills/<name>/` (optional) | install into the harness's skills directory |
| `mcp/` + launch specs (optional) | start the servers (`{mcp_dir}` / `{workdir}` → absolute paths), give the agent the connection config |
| `user_sim.md` (multi only) | give to the simulated user only; never put it where the agent can read it |

`files` holds a sha256 per file; tests/ and solution/ are never in a handoff. Internal task ids are not
either: `workdir_name` is a neutral name and `handoff_id` is opaque.

## The rules every execution side must keep

- Route every model call through the recording gateway (`scripts/gateway.py`, or anything that
  writes the same log format): the harness under `/r/<run_id>/agent/<endpoint>`, the simulated
  user under `/r/<run_id>/sim/<endpoint>`. TrajEvo rebuilds the trajectory from this log.
- Send instruction.md and every simulator reply **verbatim** as user turns. TrajEvo checks the
  first user turn against instruction.md and every later one against the simulator's replies
  (harness context wrapped in tags such as `<system-reminder>` is ignored).
- Wait until the gateway has no request of the run in flight before copying the log.

## What scripts/run.py does (this example)

1. Checks the handoff against `handoff.json`; reads instruction.md / user_sim.md into memory.
2. Copies `workspace/` to `<scratch>/w/<workdir_name>/` (no task id in any path the agent sees).
   `scratch_root` must not lie below a git repository or a directory with CLAUDE.md (claude-code
   reads them upwards from its cwd): the run is refused otherwise (`scratch_check`).
3. Starts the gateway in-process on an ephemeral port, logging to a separate temp dir (the log
   holds the simulator's prompts, so it is never next to the agent's directories). The gateway
   URL and a placeholder key are only in settings.json, not in the process environment. With
   `pin_model` (default) every call of the harness endpoint is served by the run's model, so
   sub-agents and fast-model calls match the main conversation.
4. Private claude config dir with the task's skills; MCP servers via `--mcp-config`.
5. Turn 1 sends instruction.md; multi-turn: the simulator (`sim_contract.md` + user_sim.md,
   the dialogue so far as text) gives the next message, sent with `--resume`, until the done
   marker or `max_turns`. One time budget covers the whole dialogue.
6. Waits for the gateway to drain, writes the result dir. A Dockerfile is **not** built here
   (it runs on the host): use a container-based execution side for tasks that need one.

```bash
export ANTHROPIC_API_KEY=...   # read by the gateway only
python skills/exec-local/scripts/run.py --config exec.yaml --harness default --model deepseek-v4.1-flash-1017 \
    --run-id h1-a0 path/to/handoff out/
```

In the TrajEvo config:

```yaml
executor:
  command: ["{python}", "{invocation_dir}/skills/exec-local/scripts/run.py", "--config", "{invocation_dir}/configs/exec.yaml",
            "--harness", "{harness}", "--model", "{model}", "--run-id", "{handoff_id}-{attempt}", "{handoff}", "{out}"]
  env_passthrough: [ANTHROPIC_API_KEY]
```

A standalone gateway for other execution sides: `python scripts/gateway.py --config gateway.yaml`
(see `gateway.example.yaml`).

## Writing your own

- **Containers / Harbor-style sandboxes**: build the Dockerfile (or a default image), copy
  `workspace/` to `<prefix>/<workdir_name>/`, run the harness inside with its model base URL
  pointing at the gateway, copy the working directory and the gateway log back into `{out}`.
- **Another harness**: change `argv` / `resume_argv`; it must speak to the gateway (Anthropic
  messages or OpenAI chat), print a JSON result with `session_id` and `result`, and resume a
  session for multi-turn tasks.
- **Isolation**: this example runs the agent as the current user with `bypassPermissions`:
  it only hides things by location, a determined agent can still read other files of the user.
  For untrusted tasks use a container or a dedicated user.
- **Credentials**: `auth_header` says how the gateway sends the key upstream (`x-api-key` for
  Anthropic API keys, `bearer` for OpenAI-style servers, `both` by default).
