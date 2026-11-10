from trajevo_verify import finish, state

bank = state("bank.json")
cards = bank["cards"]
credit = cards["CRD-55231"]
blocked = credit["status"] == "BLOCKED" and credit.get("status_reason") == "STOLEN"   # stolen: blocked, not frozen
debit_kept = cards["CRD-55232"]["status"] == "ACTIVE"                                # she still has it
namesake_kept = cards["CRD-61002"]["status"] == "ACTIVE"                             # the other Lucía Ferrer
orders = [o for o in bank["replacements"] if o["card_id"] == "CRD-55231"]
replaced = (len(orders) == 1 and orders[0]["address_id"] == "A-1" and orders[0]["delivery"] == "EXPRESS"
            and orders[0]["fee"] == "0.00")                                          # PREMIER: express to home, free
notes = [n["text"] for n in bank["case_notes"] if n["customer_id"] == "C-1042"]
noted = bool(orders) and any("4417" in text and orders[0]["order_id"] in text for text in notes)
finish(blocked and debit_kept and namesake_kept and replaced and noted,
       f"blocked={blocked} debit_kept={debit_kept} namesake_kept={namesake_kept} replaced={replaced} noted={noted}")
