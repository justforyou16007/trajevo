from trajevo_verify import finish, state

ok = state("ledger.json")["entries"]["EX-1"]["status"] == "CLEARED"
finish(ok, "EX-1 cleared" if ok else "EX-1 is still open")
