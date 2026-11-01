import json
from pathlib import Path

try:
    actual = json.loads(Path('/app/shipping.json').read_text())
except (FileNotFoundError, ValueError):
    actual = None
passed = actual == {'destination': 'Bayside', 'method': 'express'}
Path('/logs/verifier/reward.json').write_text(json.dumps({'task_completed_correctly': int(passed)}))
