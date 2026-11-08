from trajevo_verify import finish, state

ledger, outbox = state("ledger.json"), state("outbox.json")
cleared = ledger["entries"]["EX-7"]["status"] == "CLEARED"
untouched = ledger["entries"]["EX-8"]["status"] == "OPEN"
notified = any(n["to"] == "mara.velden@example.org" and "EX-7" in n["body"] and "84.10" in n["body"] for n in outbox["notices"])
finish(cleared and untouched and notified, f"cleared={cleared} untouched={untouched} notified={notified}")
