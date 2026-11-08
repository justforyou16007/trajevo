#!/usr/bin/env python3
"""The customer's own app: one tool, to confirm a refund request."""
import json
import sys
from pathlib import Path

STATE = Path("state")

for line in sys.stdin:
    if not line.strip():
        continue
    request = json.loads(line)
    method, ident = request.get("method"), request.get("id")
    if ident is None:
        continue
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "customer", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "app_confirm_refund", "description": "Confirm a refund in the banking app.",
                             "inputSchema": {"type": "object", "properties": {"entry_id": {"type": "string"}}, "required": ["entry_id"]}}]}
    elif method == "tools/call":
        outbox = json.loads((STATE / "outbox.json").read_text(encoding="utf-8"))
        outbox.setdefault("confirmations", []).append(request["params"]["arguments"]["entry_id"])
        (STATE / "outbox.json").write_text(json.dumps(outbox), encoding="utf-8")
        result = {"content": [{"type": "text", "text": "confirmed"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
