#!/bin/bash
set -eu
cat > /app/brief.md <<'EOF'
Checkout requests stalled after the cache timeout increased from 2 to 40 seconds
at 09:00. Cache connections were exhausted by 09:03. Reverting the timeout at
09:05 restored checkout by 09:07. No lost orders were confirmed. Add a configuration
regression test and a canary check for checkout latency before future rollout.
EOF
