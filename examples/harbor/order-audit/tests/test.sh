#!/bin/bash
# Harbor verifier entrypoint. All grading logic lives in /tests/check.py.
#
# Exit 0  -> grading ran; /logs/verifier/reward.json was written (a zero
#            reward here means the agent's output was missing or wrong).
# Exit 2  -> infrastructure failure; no reward file is written, so Harbor
#            records a verifier error rather than a task failure.
set -u

if ! command -v python3 >/dev/null 2>&1; then
    echo "INFRASTRUCTURE ERROR: python3 is not available" >&2
    exit 2
fi

if [ ! -f /tests/check.py ]; then
    echo "INFRASTRUCTURE ERROR: /tests/check.py is missing" >&2
    exit 2
fi

exec python3 /tests/check.py