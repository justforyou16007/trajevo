from trajevo_verify import finish, state

bank = state("bank.json")
blocked = bank["cards"]["CRD-10001"]["status"] == "BLOCKED"
orders = bank["replacements"]
charged = len(orders) == 1 and orders[0]["fee"] == "15.00"  # express for a STANDARD customer costs the fee
finish(blocked and charged, f"blocked={blocked} orders={orders}")
