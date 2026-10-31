---
name: exec-docker
description: Docker execution side for TrajEvo handoffs using an approved cached runtime with pinned Claude Code, Codex CLI and common tools; each attempt is isolated and offline except for its recording model gateway.
---

# exec-docker

Same contract as `exec-local` (handoff dir in; `gateway.jsonl`, `workspace/`, `result.json`
out; see its SKILL.md), but the agent runs in a container. `scripts/run_docker.py` reuses
exec-local's gateway, simulated user and result handling and replaces only the agent side.

## Per attempt

1. **Image.** `images/runtime.Dockerfile` explicitly installs Claude Code 2.1.201 and Codex
   CLI 0.164.0 through pinned npm packages, alongside Python, Node.js, Git, build tools and
   Reward Kit. It creates the non-root agent and MCP users once. Prewarm with
   `python scripts/run_docker.py images --config exec.yaml`. A task must use the configured
   approved base (`FROM trajevo-runtime:24.04` by default); it resolves to the cached
   content-hashed runtime. Other FROM images and external COPY --from images are rejected.
   The author image derives from the same runtime. Only task-specific additions build
   per task; attempts reuse the image. Installing a CLI does not implement its adapter:
   Claude Code is currently the verified harness; Codex still needs native configuration
   and event/session adaptation.
2. **Network.** An `--internal` docker network (no route out, not even DNS). A relay container
   (stdlib TCP forwarder) joins it under the alias `gateway` and also sits on the default
   network, forwarding to the gateway on this machine (`host.docker.internal`). The harness
   talks to `http://gateway:8080/r/<run_id>/agent/<endpoint>`; nothing else is reachable.
3. **Container.** `docker run -d --init --network <internal> --cpus/--memory … sleep infinity`;
   `workspace/` is copied to `<workdir_prefix>/<workdir_name>/` (default `/workspace/...`) and
   owned by `agent`; settings.json (gateway URL + placeholder key) and the task's skills go to a
   fresh config dir `/home/agent/.trajevo`; MCP files to `/opt/trajevo/mcp`, owned by the user
   `mcp` with mode 700. Each server's launch spec (with `{mcp_dir}` / `{workdir}` resolved) is
   written by root to `/opt/trajevo/launch/<name>.json`, and the harness gets
   `sudo -n -u mcp /usr/local/bin/trajevo-mcp <name>` as the server command: sudo allows the
   agent only that launcher, which only starts declared servers. The agent reaches the servers'
   data through their tools, never by reading the files.
4. **Turns.** `docker exec -i -u agent -w <workdir> … claude -p …`, prompt on stdin; multi-turn
   tasks continue with `--resume` in the same container. The simulated user runs on this
   machine and is logged through the same gateway (kind `sim`).
5. **Afterwards.** `docker cp` brings the working directory back to `{out}/workspace`; the
   containers and the network are removed (`docker.keep_failed: true` keeps them after a failed
   turn for inspection).

## Checks for judges

`run_docker.py check --config exec.yaml --dir DIR [--dockerfile F] -- COMMAND …` runs COMMAND in
the task's runtime image (built as above), offline, with DIR mounted as the working directory.
Point TrajEvo's `execution.runtime_command` at it so judges can verify in the task's own
environment (LibreOffice recalculation, the task's tools and tests):

```yaml
execution:
  runtime_command: ["{python}", "<skills>/exec-docker/scripts/run_docker.py", "check",
                    "--config", "{invocation_dir}/configs/exec.yaml", "--dir", "{dir}", "--dockerfile", "{dockerfile}"]
```

## Config

`configs/exec.example.yaml` at the repository root; the `docker:` section:

| key | default | |
|---|---|---|
| `default_base` | `trajevo-runtime:24.04` | base when the task has no Dockerfile |
| `bases` | approved name → `images/runtime.Dockerfile` | host-owned allowlist of prepared runtimes |
| `workdir_prefix` | `/workspace` | `<prefix>/<workdir_name>` is the agent's cwd |
| `user`, `home` | `agent`, `/home/agent` | the non-root user of the harness images |
| `cpus`, `memory` | `2`, `2g` | per task container |
| `gateway_host` | `host.docker.internal` | how the relay reaches this machine |
| `copy_in` | `{}` | extra host files to copy in (custom harnesses) |
| `keep_failed` | `false` | keep containers of failed turns |

Tell the generation side about the environment with `runtime` in the TrajEvo
config (bases, offline at run time, preinstalled tools), so builders write Dockerfiles that
only use supported bases and install what they need at build time.

## Requirements

Docker (Linux containers), a prebuilt approved runtime and the `trajevo` package on this machine.
First preparation requires download access; no model credentials are baked into images.
Verified on Docker Desktop for Windows: a container reaches
a service bound to 127.0.0.1 on the host through `host.docker.internal`.

## Native verifier

The host calls `check --verifier --workdir /workspace/NAME -- bash /tests/test.sh` with a private bundle.
The final workspace, authored tests and verifier logs are mounted at their native paths; final MCP state
is mounted at /opt/trajevo/mcp. `WORKDIR`, `TESTS_DIR`, `VERIFIER_LOG_DIR`, `PYTHON`, `MCP_DIR`,
`INITIAL_WORKSPACE`, `INITIAL_MCP`, `TRANSCRIPT` are provided. The process must finish successfully;
reward.json uses separate score/passed fields, or reward.txt passes strictly at 1.
Native Docker COPY inputs come from environment/ with MCP's private data excluded. The same public
context is used for solver, reference and verifier; tests and solutions are never Docker build inputs.
`check --environment DIR` supplies that context for MCP smoke checks.

The 24.04 harness includes Reward Kit 0.2.0. A model-using verifier gets a model-only gateway with
placeholder keys, while the real credential stays in the host. `check --cleanup` is part of the runtime
adapter contract and is invoked even after the outer verifier wrapper times out. Reference execution
must return `out/solve.result.json` with the script's returncode only after collecting outputs successfully;
wrapper failures without this record are infrastructure errors. For native Linux set
`docker.gateway_bind_host` (and exec-env's `env.gateway_bind_host`) to a Docker-reachable bridge address.
