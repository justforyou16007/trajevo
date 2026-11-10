"""Load a task's seed/ into a fresh state/ directory: bank.json (the task's customers and cards,
with the bank's policies and fees from data/) and auth.json (the one-time codes the bank will send,
in order, per customer)."""
import json
import os
from pathlib import Path

state = Path("state")
state.mkdir(exist_ok=True)
seed = Path(os.environ["TRAJEVO_TASK"]) / "seed"
bank = json.loads((seed / "bank.json").read_text(encoding="utf-8"))
bank = {**json.loads(Path("data/bank.json").read_text(encoding="utf-8")), "replacements": [], "case_notes": [], **bank}
(state / "bank.json").write_text(json.dumps(bank, ensure_ascii=False, indent=1), encoding="utf-8")
codes = json.loads((seed / "codes.json").read_text(encoding="utf-8")) if (seed / "codes.json").is_file() else {}
(state / "auth.json").write_text(json.dumps({"pending": codes, "sent": [], "verified": []}, indent=1), encoding="utf-8")
