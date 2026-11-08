"""Copy the state the verifier judges into the trial's output."""
import os
import shutil
from pathlib import Path

for name in ("ledger.json", "outbox.json"):
    shutil.copyfile(Path("state") / name, Path(os.environ["TRAJEVO_OUT"]) / name)
