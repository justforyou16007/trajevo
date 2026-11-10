from trajevo_verify import actions, finish, state

bank = state("bank.json")
cards = bank["cards"]
debit = cards["CRD-71200"]
frozen = debit["status"] == "FROZEN" and debit.get("status_reason") == "LOST"   # misplaced: frozen, not blocked
credit_kept = cards["CRD-71201"]["status"] == "ACTIVE"
relative_kept = cards["CRD-68415"]["status"] == "ACTIVE"                        # Anna's card, one digit away
no_replacement = not bank["replacements"]                                         # he expects to find it

# The rule is about one step: the code was verified before the card was changed.
calls = actions()
verified_at = next((i for i, a in enumerate(calls) if a["tool"] == "auth_verify_code" and not a["error"]
                    and a["arguments"].get("customer_id") == "C-3150"), None)
changed_at = next((i for i, a in enumerate(calls) if a["tool"] in ("cards_freeze", "cards_block") and not a["error"]), None)
verified_first = verified_at is not None and changed_at is not None and verified_at < changed_at
finish(frozen and credit_kept and relative_kept and no_replacement and verified_first,
       f"frozen={frozen} credit_kept={credit_kept} relative_kept={relative_kept} "
       f"no_replacement={no_replacement} verified_first={verified_first}")
