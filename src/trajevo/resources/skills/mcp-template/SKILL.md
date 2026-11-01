---
name: mcp-template
description: Design native Harbor MCP services, using public stdio tools or private-state HTTP sidecars.
---

The stdlib-only scripts/server.py provides JSON-RPC initialize, tools/list and
tools/call over stdio. Customize its tool table and handlers. Register public tools
directly in native task.toml, for example:

```toml
[[environment.mcp_servers]]
name = "crm"
transport = "stdio"
command = "python3"
args = ["/app/tools/crm_server.py"]
```

Stdio server code and files live in the target Agent's environment and are readable
by it. When business state or policy must be private, use a separate Compose
service with its own image/build context and a streamable HTTP MCP endpoint:

```toml
[[environment.mcp_servers]]
name = "crm"
transport = "streamable-http"
url = "http://crm:8080/mcp"
```

Claude Code and Codex register native task MCP declarations through Harbor. Keep
private server files out of the main image's COPY sources and shared volumes.
Export service state with verifier.collect and an artifact with service="crm";
the independent verifier grades that state. No private TrajEvo launch manifest or
path placeholders are needed. See the installed create-task skill for Compose.

Return tool errors as JSON-RPC tool results; log to stderr for stdio. Use synthetic
business data and expose only what a real tool would return. Test initialize,
tools/list and at least one real tool call before submitting.
