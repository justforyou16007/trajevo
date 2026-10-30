---
name: exec-env
description: Direction environments for `trajevo data` - one container per feedback direction in which a long agent session collects real material and writes tasks, talking to the hub only through the `trajevo-env` command (check / calibrate / status). Ships the shared environment image (Ubuntu 24.04 with data/document tooling, claude-code and codex) and the script that starts a session in it. Use as hub.env_command when direction sessions should run isolated from this machine.
---

# exec-env

`trajevo data` runs every direction of a feedback.md as one agent session that drives itself:
collect material -> write a task (Harbor layout) -> `trajevo-env check` -> `trajevo-env
calibrate` -> rework from the report. The hub (on this machine) owns everything else: it
snapshots and checks tasks, builds runtimes, starts the attempt containers (exec-docker), runs
the judges, writes the reports. The session never gets Docker access.

## Pieces

| file | what |
|---|---|
| `scripts/trajevo_env.py` | the `trajevo-env` command (stdlib only): `status`, `check TASK`, `calibrate TASK [--wait]`, `wait JOB` |
| `scripts/run_env.py` | starts one direction session in a container (`hub.env_command`) |
| `images/env.Dockerfile` | the shared environment: `skillsbench-ubuntu-base:cc` + office / PDF / media tools, python data stack, claude-code, codex, `trajevo-env` |

## run_env.py

```
python run_env.py --config exec.yaml --work DIR --prompt FILE --model M --port P --token T \
                  --direction D --skills JSON --out DIR
```

- builds `images/env.Dockerfile` once (tag by content hash);
- starts the recording gateway on this machine (exec-local's) for the session's own model calls
  (logged to `OUT/gateway.jsonl`; the key stays here, the session sees a placeholder);
- `docker run` the environment with the work dir bind-mounted at `/work` (cwd), the skills in a
  fresh claude config dir, `TRAJEVO_ENV_URL=http://host.docker.internal:<port>`, token and
  direction in the environment; the network is open (collecting needs it);
- runs `claude -p` with the prompt on stdin, model `M` (e.g. `deepseek-v4.1-flash-1017[1M]`:
  a 1M window, the session does not compact); waits; removes the container.

`exec.yaml` is exec-docker's; the `env:` section sets `cpus`, `memory`, `image_base`.

## Config (TrajEvo side)

```yaml
hub:
  env_command: ["{python}", ".../skills/exec-env/scripts/run_env.py", "--config", "{config_dir}/exec.yaml",
                "--work", "{work}", "--prompt", "{prompt}", "--model", "{model}", "--port", "{service_port}",
                "--token", "{token}", "--direction", "{direction}", "--skills", "{skills}", "--out", "{out}"]
  env_passthrough: [ANTHROPIC_AUTH_TOKEN]
harness:
  direction_model: "deepseek-v4.1-flash-1017[1M]"
agents:
  roles:
    direction:
      skills: [.../skills/author-task, .../skills/collect, .../skills/fetch-github, .../skills/fetch-hf,
               .../skills/fetch-arxiv, .../skills/mcp-template]
executor:
  solve_command: ["{python}", ".../skills/exec-docker/scripts/run_docker.py", "solve", "--config",
                  "{config_dir}/exec.yaml", "--solution", "{solution}", "{handoff}", "{out}"]
```

Without `hub.env_command` the session would run on this machine with `agents.cli`: no filesystem
isolation (it could read calibration rounds and edit the hub's state), so this needs
`hub.local_session: true` (tests, trusted runs); `trajevo-env` is then `python <this>/scripts/trajevo_env.py`.

The service listens on `hub.bind_host` (127.0.0.1). Docker Desktop routes `host.docker.internal`
to the host's loopback; on native Linux set it to the docker bridge address (e.g. 172.17.0.1).
With `grading.runtime_command` set (exec-docker `check`), the MCP smoke check of a submitted task
runs offline in the task's runtime instead of on this machine.

## Solving sessions (calibration attempts)

They are exec-docker attempts. For a 128K window with claude-code set
`"autoCompactWindow": 128000` in the harness `settings` of exec.yaml; for codex pass
`-c model_context_window=128000 -c model_auto_compact_token_limit=128000` and use
`wire_api = "responses"` (the gateway then needs `v1/responses` in `allowed_paths`).
