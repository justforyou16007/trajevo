#!/usr/bin/env python3
"""The customer's own banking app, for the simulated user of a conversation: it shows the latest
one-time code the bank sent them. The agent never sees this tool."""
import json
import sys
from pathlib import Path

TOOLS = [{"name": "app_show_code", "description": "Open the banking app and read the latest one-time code it received.",
          "inputSchema": {"type": "object", "properties": {}}}]


def latest_code():
    sent = json.loads((Path("state") / "auth.json").read_text(encoding="utf-8"))["sent"]
    return f"Your Marisma code is {sent[-1]['code']}" if sent else "No new codes."


for line in sys.stdin:
    if not line.strip():
        continue
    request = json.loads(line)
    method, ident = request.get("method"), request.get("id")
    if ident is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "customer_app", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": latest_code()}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
