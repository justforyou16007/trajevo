#!/usr/bin/env bash
# Phase 0: drive the local student model with codex through the logging gateway.
#
#   CONFIG=configs/default.yaml ./scripts/phase0/codex_student.sh
#   COMPACT_LIMIT=4000 ./scripts/phase0/codex_student.sh   # force compaction on a short task
#
# Verifies: custom provider keys, chat wire API, tool calls via vLLM-Ascend, complete logs,
# that compaction triggers below the training window (CONTEXT_WINDOW / COMPACT_LIMIT, which
# should match harnesses.*.context_window / compact_at_tokens), and what compaction looks like.
set -euo pipefail

CONFIG=${CONFIG:-configs/default.yaml}
LOG_DIR=${LOG_DIR:-phase0_logs}
RID=${RID:-codex-$(date +%s)}
GATEWAY=${GATEWAY:-http://127.0.0.1:8100}
ENDPOINT=${ENDPOINT:-student}
MODEL=${MODEL:-student}
WORK=$(mktemp -d)

trajevo gateway --config "$CONFIG" --log-dir "$LOG_DIR" &
GW_PID=$!
trap 'kill $GW_PID 2>/dev/null || true; rm -rf "$WORK"' EXIT
sleep 2

printf 'def add(a, b):\n    return a - b\n' > "$WORK/calc.py"

CONTEXT_WINDOW=${CONTEXT_WINDOW:-32768}
COMPACT_LIMIT=${COMPACT_LIMIT:-24000}
# Phase 0: `--strict-config` errors on unknown keys, so this also confirms the key names.
EXTRA=(-c "model_context_window=${CONTEXT_WINDOW}" -c "model_auto_compact_token_limit=${COMPACT_LIMIT}")

codex exec --strict-config --skip-git-repo-check --ephemeral --ignore-user-config \
  --sandbox workspace-write --cd "$WORK" \
  -c 'model_provider="trajevo"' \
  -c 'model_providers.trajevo.name="trajevo"' \
  -c "model_providers.trajevo.base_url=\"$GATEWAY/r/$ENDPOINT/$RID/v1\"" \
  -c 'model_providers.trajevo.wire_api="chat"' \
  ${EXTRA[@]+"${EXTRA[@]}"} \
  -m "$MODEL" \
  "calc.py has a bug in add(). Fix it, then write a small test file and run it to prove the fix."

echo "=== calls ==="
python scripts/phase0/inspect_log.py "$LOG_DIR/$RID.jsonl"
echo "=== segments ==="
trajevo segments --config "$CONFIG" --log "$LOG_DIR/$RID.jsonl" --transcript "$LOG_DIR/$RID.transcript.md"
echo "Check: largest prompt_tokens above stays below COMPACT_LIMIT + one turn; compaction calls are"
echo "recognised (compacted=True / compaction segments); no rollout_issues."
