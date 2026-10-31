---
name: mcp-template
description: Minimal stdlib-only MCP stdio server template for task environments. Use when a task needs to give the agent MCP tools (a simulated business API, a lookup service) that must run on any execution side without third-party packages.
---

# mcp-template

`scripts/server.py` is a complete MCP server over stdio (JSON-RPC 2.0, newline-delimited)
that only needs the Python standard library. Copy it into the task's `environment/mcp/` directory,
rename it, and replace the example tools.

## How to use

1. Copy `scripts/server.py` to `<task>/environment/mcp/<name>_server.py`.
2. Edit the `TOOLS` table: every tool has a `description`, a JSON-schema `input_schema`
   and a Python `handler(arguments) -> str | dict`. Keep state in a data file under `environment/mcp/`
   (pass its path as an argument, as below) so the environment is reproducible.
3. Register it in `<task>/environment/mcp/servers.json`:

```json
{"mcpServers": {"crm": {"command": "python", "args": ["{mcp_dir}/crm_server.py", "--data", "{mcp_dir}/crm.json"]}}}
```

`{mcp_dir}` / `{workdir}` are replaced by the execution side with the absolute paths of the
runtime MCP directory and of the agent's working directory.
TrajEvo stages `environment/mcp/` separately at runtime, outside the agent's file access.
Do not `COPY mcp/` into the Docker image or the agent workspace; the Docker build context
contains the rest of `environment/`.

4. Test it locally before finishing:

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"lookup","arguments":{"key":"a"}}}' \
  | python environment/mcp/crm_server.py --data environment/mcp/crm.json
```

## Rules

- No answers in the server or its data: the agent sees everything a tool returns.
- Errors are returned as tool results with `isError: true`, not by crashing.
- Never print anything but JSON-RPC messages to stdout (log to stderr).
