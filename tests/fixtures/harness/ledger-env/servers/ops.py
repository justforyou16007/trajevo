#!/usr/bin/env python3
"""Exception ledger and notices of a small operations team, as one stdio MCP server. State lives in
state/ under the environment directory; seed.py fills it and export.py copies it out."""
import json
import sys
from pathlib import Path

STATE = Path("state")


def load(name):
    return json.loads((STATE / name).read_text(encoding="utf-8"))


def save(name, data):
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def list_entries(arguments):
    entries = load("ledger.json")["entries"]
    status = arguments.get("status")
    return [e for e in entries.values() if status is None or e["status"] == status]


def update_entry(arguments):
    ledger = load("ledger.json")
    entry = ledger["entries"].get(arguments["entry_id"])
    if entry is None:
        raise KeyError(f"no entry {arguments['entry_id']}")
    entry["status"] = arguments["status"]
    save("ledger.json", ledger)
    return entry


def send_notice(arguments):
    outbox = load("outbox.json")
    outbox["notices"].append({k: arguments[k] for k in ("to", "subject", "body")})
    save("outbox.json", outbox)
    return {"sent": len(outbox["notices"])}


def lookup_customer(arguments):
    customers = load("ledger.json").get("customers", {})
    if arguments["customer_id"] not in customers:
        raise KeyError(f"no customer {arguments['customer_id']}")
    return customers[arguments["customer_id"]]


TOOLS = {
    "ledger_list_entries": ({"type": "object", "properties": {"status": {"type": "string"}}}, list_entries,
                            "List ledger entries, optionally with one status."),
    "ledger_update_entry": ({"type": "object", "properties": {"entry_id": {"type": "string"}, "status": {"type": "string"}},
                             "required": ["entry_id", "status"]}, update_entry, "Set the status of one entry."),
    "notice_send": ({"type": "object", "properties": {"to": {"type": "string"}, "subject": {"type": "string"},
                                                       "body": {"type": "string"}}, "required": ["to", "subject", "body"]},
                    send_notice, "Send a notice."),
    "customer_lookup": ({"type": "object", "properties": {"customer_id": {"type": "string"}}, "required": ["customer_id"]},
                        lookup_customer, "Look up a customer record."),
}


def handle(message):
    method, ident = message.get("method"), message.get("id")
    if ident is None:
        return None
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "ops", "version": "1"}}
    if method == "tools/list":
        return {"tools": [{"name": name, "description": text, "inputSchema": schema} for name, (schema, _, text) in TOOLS.items()]}
    if method == "tools/call":
        name = message["params"]["name"]
        try:
            value = TOOLS[name][1](message["params"].get("arguments") or {})
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        except (KeyError, ValueError) as exc:
            return {"content": [{"type": "text", "text": f"error: {exc}"}], "isError": True}
    return {}


for line in sys.stdin:
    if line.strip():
        request = json.loads(line)
        result = handle(request)
        if result is not None:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
