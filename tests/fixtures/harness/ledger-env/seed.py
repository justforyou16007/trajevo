"""Load a task's seed data into a fresh state directory."""
import json
import os
from pathlib import Path

state = Path("state")
state.mkdir(exist_ok=True)
seed = Path(os.environ["TRAJEVO_TASK"]) / "seed"
(state / "ledger.json").write_text((seed / "ledger.json").read_text(encoding="utf-8"), encoding="utf-8")
(state / "outbox.json").write_text(json.dumps({"notices": []}), encoding="utf-8")
