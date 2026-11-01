#!/bin/bash
set -eu
# Missing output is a task failure, not a judge/API error.
if [ ! -s /app/brief.md ]; then
  echo '{"task_completed_correctly":0}' > /logs/verifier/reward.json
  exit 0
fi
exec rewardkit /tests/criteria
