---
name: exec-docker
description: Docker execution side for TrajEvo handoffs - every attempt runs in its own container with no network access (only the recording gateway is reachable through a relay), on an Ubuntu 24.04 / 22.04 harness image with claude-code, the task's Dockerfile layered on top, skills and MCP placed in the container, and the simulated user driven from this machine. Use as executor.command when tasks must run isolated and offline.
---

# exec-docker

Same contract as `exec-local` (handoff dir in; `gateway.jsonl`, `workspace/`, `result.json`
out; see its SKILL.md), but the agent runs in a container. `scripts/run_docker.py` reuses
exec-local's gateway, simulated user and result handling and replaces only the agent side.

## Per attempt

1. **Image.** The harness image of the base (`docker.default_base`, or the `FROM` of the task's
   Dockerfile): `images/harness-24.04.Dockerfile` (from `skillsbench-ubuntu-base:cc`: Ubuntu
   24.04 with python3, pip, git, build tools and claude-code) or `images/harness-22.04.Dockerfile`
   (plain Ubuntu 22.04 + python3, pip, git, curl, and the claude-code binary copied from the
   skillsbench image). Both add a non-root user `agent` (claude-code refuses bypassPermissions as
   root). A task Dockerfile is built on top: its `FROM ubuntu:24.04|22.04` is rewritten to the
   harness image; other bases are refused. Images are tagged by content hash and built once;
   building may use the network.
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
Point TrajEvo's `grading.runtime_command` at it so judges can verify in the task's own
environment (LibreOffice recalculation, the task's tools and tests):

```yaml
grading:
  runtime_command: ["{python}", "<skills>/exec-docker/scripts/run_docker.py", "check",
                    "--config", "{config_dir}/exec.yaml", "--dir", "{dir}", "--dockerfile", "{dockerfile}"]
```

## Config

`exec.example.yaml` next to this file; the `docker:` section:

| key | default | |
|---|---|---|
| `default_base` | `ubuntu:24.04` | base when the task has no Dockerfile |
| `bases` | 24.04 / 22.04 → `images/*.Dockerfile` | supported bases |
| `workdir_prefix` | `/workspace` | `<prefix>/<workdir_name>` is the agent's cwd |
| `user`, `home` | `agent`, `/home/agent` | the non-root user of the harness images |
| `cpus`, `memory` | `2`, `2g` | per task container |
| `gateway_host` | `host.docker.internal` | how the relay reaches this machine |
| `copy_in` | `{}` | extra host files to copy in (custom harnesses) |
| `keep_failed` | `false` | keep containers of failed turns |

Tell the generation side about the environment with `generation.runtime` in the TrajEvo
config (bases, offline at run time, preinstalled tools), so builders write Dockerfiles that
only use supported bases and install what they need at build time.

## Requirements

Docker (Linux containers), the `skillsbench-ubuntu-base:cc` image (or edit `images/`), the
`trajevo` package on this machine. Verified on Docker Desktop for Windows: a container reaches
a service bound to 127.0.0.1 on the host through `host.docker.internal`.
