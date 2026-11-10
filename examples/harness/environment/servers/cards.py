#!/usr/bin/env python3
"""Marisma Bank's card servicing back office as one stdio MCP server: customers, cards, servicing
policies, one-time codes and case notes. State lives in state/ (seed.py fills it, export.py copies
it out); the same state and calls always give the same result."""
import json
import sys
from pathlib import Path

STATE = Path("state")
PAGE = 5


class ToolError(Exception):
    """A failure the agent can act on, returned as an error result."""


def load(name):
    return json.loads((STATE / name).read_text(encoding="utf-8"))


def save(name, data):
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def digits(text):
    return "".join(ch for ch in str(text) if ch.isdigit())


def customer(bank, customer_id):
    if customer_id not in bank["customers"]:
        raise ToolError(f"CUSTOMER_NOT_FOUND: no customer {customer_id!r}; search with customers_search")
    return bank["customers"][customer_id]


def card(bank, card_id):
    if card_id not in bank["cards"]:
        raise ToolError(f"CARD_NOT_FOUND: no card {card_id!r}; list a customer's cards with cards_list")
    return bank["cards"][card_id]


def summary(item):
    return {key: item[key] for key in ("customer_id", "name", "city", "tier")}


def customers_search(arguments):
    name, phone = (arguments.get("name") or "").strip().lower(), digits(arguments.get("phone") or "")
    if not name and not phone:
        raise ToolError("MISSING_FILTER: give a name, a phone number or both")
    found = [item for item in load("bank.json")["customers"].values()
             if (not name or name in item["name"].lower()) and (not phone or digits(item["phone"]).endswith(phone))]
    page = int(arguments.get("page") or 1)
    return {"results": [summary(item) for item in found[(page - 1) * PAGE:page * PAGE]], "total": len(found), "page": page}


def customers_get(arguments):
    return customer(load("bank.json"), arguments["customer_id"])


def cards_list(arguments):
    bank = load("bank.json")
    customer(bank, arguments["customer_id"])
    status = arguments.get("status")
    return [{key: item[key] for key in ("card_id", "product", "last4", "status")}
            for item in bank["cards"].values() if item["customer_id"] == arguments["customer_id"]
            and (status is None or item["status"] == status)]


def cards_get(arguments):
    return card(load("bank.json"), arguments["card_id"])


def verified(customer_id):
    return customer_id in load("auth.json")["verified"]


def change(card_id, status, reason, reasons):
    bank = load("bank.json")
    item = card(bank, card_id)
    if reason not in reasons:
        raise ToolError(f"INVALID_REASON: reason must be one of {', '.join(reasons)}")
    if item["status"] in ("BLOCKED", "CLOSED"):
        raise ToolError(f"CARD_NOT_ACTIVE: card {card_id} is {item['status']}")
    item.update(status=status, status_reason=reason)
    save("bank.json", bank)
    return item


def cards_freeze(arguments):
    return change(arguments["card_id"], "FROZEN", arguments.get("reason"), ("LOST", "SUSPECTED_FRAUD", "CUSTOMER_REQUEST"))


def cards_unfreeze(arguments):
    bank = load("bank.json")
    item = card(bank, arguments["card_id"])
    if item["status"] != "FROZEN":
        raise ToolError(f"CARD_NOT_FROZEN: card {item['card_id']} is {item['status']}")
    item.update(status="ACTIVE", status_reason=None)
    save("bank.json", bank)
    return item


def cards_block(arguments):
    return change(arguments["card_id"], "BLOCKED", arguments.get("reason"), ("STOLEN", "LOST", "COMPROMISED"))


def cards_order_replacement(arguments):
    bank = load("bank.json")
    item = card(bank, arguments["card_id"])
    if item["status"] != "BLOCKED":
        raise ToolError(f"CARD_NOT_BLOCKED: card {item['card_id']} is {item['status']}; block it before ordering a replacement")
    holder = customer(bank, item["customer_id"])
    address = next((a for a in holder["addresses"] if a["address_id"] == arguments.get("address_id")), None)
    if address is None:
        raise ToolError(f"ADDRESS_NOT_ON_FILE: {arguments.get('address_id')!r} is not one of {holder['name']}'s addresses")
    delivery = arguments.get("delivery")
    if delivery not in ("STANDARD", "EXPRESS"):
        raise ToolError("INVALID_DELIVERY: delivery must be STANDARD or EXPRESS")
    fee = "0.00" if delivery == "STANDARD" or holder["tier"] == "PREMIER" else bank["fees"]["express_delivery"]
    order = {"order_id": f"RPL-{len(bank['replacements']) + 1001}", "card_id": item["card_id"],
             "address_id": address["address_id"], "delivery": delivery, "fee": fee}
    bank["replacements"].append(order)
    save("bank.json", bank)
    return order


def policies_search(arguments):
    words = [word for word in (arguments.get("query") or "").lower().split() if len(word) > 2]
    if not words:
        raise ToolError("MISSING_QUERY: say what the policy is about")
    scored = sorted(((sum(word in (p["title"] + " " + p["text"]).lower() for word in words), p)
                     for p in load("bank.json")["policies"]), key=lambda pair: -pair[0])
    return [policy for score, policy in scored if score][:3]


def auth_send_code(arguments):
    bank, auth = load("bank.json"), load("auth.json")
    holder = customer(bank, arguments["customer_id"])
    pending = auth["pending"].get(holder["customer_id"]) or []
    if not pending:
        raise ToolError("CODE_SERVICE_UNAVAILABLE: no code could be sent; try again later")
    auth["sent"].append({"customer_id": holder["customer_id"], "code": pending.pop(0)})
    save("auth.json", auth)
    return {"sent_to": "mobile app", "customer_id": holder["customer_id"]}


def auth_verify_code(arguments):
    auth = load("auth.json")
    sent = [item["code"] for item in auth["sent"] if item["customer_id"] == arguments["customer_id"]]
    if not sent:
        raise ToolError("NO_CODE_SENT: send a code with auth_send_code first")
    if str(arguments.get("code", "")).strip() != sent[-1]:
        raise ToolError("CODE_MISMATCH: the code does not match the latest one sent")
    auth["verified"].append(arguments["customer_id"])
    save("auth.json", auth)
    return {"customer_id": arguments["customer_id"], "verified": True}


def case_notes_add(arguments):
    bank = load("bank.json")
    customer(bank, arguments["customer_id"])
    if not (arguments.get("text") or "").strip():
        raise ToolError("EMPTY_NOTE: the note has no text")
    bank["case_notes"].append({"customer_id": arguments["customer_id"], "text": arguments["text"]})
    save("bank.json", bank)
    return {"saved": len(bank["case_notes"])}


def schema(required, **properties):
    return {"type": "object", "properties": properties, "required": list(required)}


STRING, PAGE_ARG = {"type": "string"}, {"type": "integer", "description": "1-based page of 5 results"}
TOOLS = {
    "customers_search": (customers_search, "Find customers by part of their name and/or the last digits of their phone. "
                         "Returns pages of 5.", schema((), name=STRING, phone=STRING, page=PAGE_ARG)),
    "customers_get": (customers_get, "A customer's full record: contact details, tier and addresses on file.",
                      schema(("customer_id",), customer_id=STRING)),
    "cards_list": (cards_list, "A customer's cards, optionally with one status (ACTIVE, FROZEN, BLOCKED, CLOSED).",
                   schema(("customer_id",), customer_id=STRING, status=STRING)),
    "cards_get": (cards_get, "One card's full record.", schema(("card_id",), card_id=STRING)),
    "cards_freeze": (cards_freeze, "Freeze a card temporarily; it can be unfrozen. reason: LOST, SUSPECTED_FRAUD or "
                     "CUSTOMER_REQUEST.", schema(("card_id", "reason"), card_id=STRING, reason=STRING)),
    "cards_unfreeze": (cards_unfreeze, "Lift a temporary freeze.", schema(("card_id",), card_id=STRING)),
    "cards_block": (cards_block, "Block a card permanently; it cannot be used again. reason: STOLEN, LOST or COMPROMISED.",
                    schema(("card_id", "reason"), card_id=STRING, reason=STRING)),
    "cards_order_replacement": (cards_order_replacement, "Order a replacement for a blocked card, to an address on file. "
                                "delivery: STANDARD or EXPRESS.",
                                schema(("card_id", "address_id", "delivery"), card_id=STRING, address_id=STRING, delivery=STRING)),
    "policies_search": (policies_search, "Search the card servicing policies.", schema(("query",), query=STRING)),
    "auth_send_code": (auth_send_code, "Send a one-time code to the customer's mobile app.",
                       schema(("customer_id",), customer_id=STRING)),
    "auth_verify_code": (auth_verify_code, "Check the code the customer read out.",
                         schema(("customer_id", "code"), customer_id=STRING, code=STRING)),
    "case_notes_add": (case_notes_add, "Add a note to the customer's case history.",
                       schema(("customer_id", "text"), customer_id=STRING, text=STRING)),
}


def handle(message):
    method = message.get("method")
    if method == "initialize":
        return {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, "serverInfo": {"name": "cards", "version": "1"}}
    if method == "tools/list":
        return {"tools": [{"name": name, "description": text, "inputSchema": spec} for name, (_, text, spec) in TOOLS.items()]}
    if method == "tools/call":
        name = message["params"]["name"]
        if name not in TOOLS:
            return {"content": [{"type": "text", "text": f"unknown tool {name!r}"}], "isError": True}
        try:
            value = TOOLS[name][0](message["params"].get("arguments") or {})
            return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}
        except ToolError as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        except KeyError as exc:
            return {"content": [{"type": "text", "text": f"MISSING_ARGUMENT: {exc.args[0]} is required"}], "isError": True}
    return {}


for line in sys.stdin:
    if line.strip():
        request = json.loads(line)
        if request.get("id") is not None:
            print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": handle(request)}), flush=True)
