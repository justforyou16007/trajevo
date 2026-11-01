import json
from pathlib import Path

path = Path('/state/final.json')
if not path.is_file():
    raise RuntimeError('required sidecar state was not collected')
passed = json.loads(path.read_text()) == {'amber-17': 13, 'jade-42': 8}
Path('/logs/verifier/reward.json').write_text(json.dumps({'task_completed_correctly': int(passed)}))
