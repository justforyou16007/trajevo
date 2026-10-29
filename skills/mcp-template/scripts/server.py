"""Minimal MCP server over stdio, standard library only.

Protocol: newline-delimited JSON-RPC 2.0 (initialize, tools/list, tools/call, ping).
Replace the example tools in TOOLS; keep state in the --data JSON file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

PROTOCOL_VERSION = "2024-11-05"
DATA: dict[str, Any] = {}


def lookup(arguments: dict[str, Any]) -> Any:
    key = str(arguments.get("key", ""))
    if key not in DATA:
        raise KeyError(f"no record {key!r}")
    return DATA[key]


def list_keys(_arguments: dict[str, Any]) -> Any:
    return sorted(DATA)


TOOLS: dict[str, dict[str, Any]] = {
    "lookup": {
        "description": "Return the record stored under a key.",
        "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]},
        "handler": lookup,
    },
    "list_keys": {
        "description": "List every key.",
        "input_schema": {"type": "object", "properties": {}},
        "handler": list_keys,
    },
}


def _result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle(message: dict[str, Any]) -> dict[str, Any] | None:
    method, request_id = message.get("method"), message.get("id")
    if request_id is None:
        return None  # a notification (e.g. notifications/initialized)
    if method == "initialize":
        return _result(request_id, {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                                    "serverInfo": {"name": Path(__file__).stem, "version": "1.0"}})
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": [{"name": n, "description": t["description"],
                                               "inputSchema": t["input_schema"]} for n, t in TOOLS.items()]})
    if method == "tools/call":
        params = message.get("params") or {}
        tool = TOOLS.get(params.get("name"))
        if tool is None:
            return _error(request_id, -32602, f"unknown tool {params.get('name')!r}")
        handler: Callable[[dict[str, Any]], Any] = tool["handler"]
        try:
            value = handler(params.get("arguments") or {})
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            return _result(request_id, {"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as exc:  # noqa: BLE001 - tool errors go back to the agent
            return _result(request_id, {"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True})
    return _error(request_id, -32601, f"method {method!r} not found")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", help="JSON file with the server's state")
    args = parser.parse_args()
    if args.data:
        DATA.update(json.loads(Path(args.data).read_text(encoding="utf-8")))
    stdin = open(sys.stdin.fileno(), encoding="utf-8", closefd=False)
    for line in stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            reply: dict[str, Any] | None = _error(None, -32700, "parse error")
        else:
            reply = handle(message) if isinstance(message, dict) else _error(None, -32600, "invalid request")
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
