#!/usr/bin/env bash
# Phase 0: drive the local student model with claude-code through the logging gateway.
#
#   CONFIG=configs/default.yaml ./scripts/phase0/claude_student.sh
#
# claude-code speaks the Anthropic Messages API, so this first checks whether the upstream
# (vLLM-Ascend) answers /v1/messages at all. The gateway logs the calls with protocol
# "anthropic"; v1 cannot turn those into SFT segments yet — see README "Phase 0".
# Note: --autocompact only accepts 100k–1M, so claude-code cannot compact inside a 32K window;
# check what it does when the upstream --max-model-len is smaller (error? earlier compaction?).
set -euo pipefail

CONFIG=${CONFIG:-configs/default.yaml}
LOG_DIR=${LOG_DIR:-phase0_logs}
RID=${RID:-claude-$(date +%s)}
GATEWAY=${GATEWAY:-http://127.0.0.1:8100}
ENDPOINT=${ENDPOINT:-student}
MODEL=${MODEL:-student}
WORK=$(mktemp -d)

trajevo gateway --config "$CONFIG" --log-dir "$LOG_DIR" &
GW_PID=$!
trap 'kill $GW_PID 2>/dev/null || true; rm -rf "$WORK"' EXIT
sleep 2

printf 'def add(a, b):\n    return a - b\n' > "$WORK/calc.py"

cd "$WORK"
ANTHROPIC_BASE_URL="$GATEWAY/r/$ENDPOINT/$RID" ANTHROPIC_API_KEY=trajevo-local \
claude -p "calc.py has a bug in add(). Fix it, then write a small test file and run it to prove the fix." \
  --bare --output-format stream-json --verbose \
  --permission-mode acceptEdits --allowedTools "Read Write Edit Glob Grep Bash" \
  --disallowedTools "Task WebFetch WebSearch" --no-session-persistence \
  --model "$MODEL" > "$OLDPWD/$LOG_DIR/$RID.stdout.jsonl" || true
cd "$OLDPWD"

echo "=== calls ==="
python scripts/phase0/inspect_log.py "$LOG_DIR/$RID.jsonl"
