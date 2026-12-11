#!/bin/bash
# Daily job on the prod box: update data, run paper (and live, if enabled), post a report.
set -euo pipefail
ROOT=/opt/mtc
set -a; source "$ROOT/env"; set +a
cd "$ROOT/engine"
MTC=".venv/bin/mtc"
CONFIG="${MTC_CONFIG:-$ROOT/engine/config/allocations.toml}"
DATA="${MTC_DATA:-/Users/Shared/mtc/data/bars}"

# 1. Append today's bars to $DATA. Replace with the recorder for our venue/vendor.
if [ -x "$ROOT/infra/record-bars.sh" ]; then "$ROOT/infra/record-bars.sh" "$DATA"; fi

# 2. Paper trading (always) and live trading (only when enabled).
$MTC --config "$CONFIG" paper --data "$DATA"
if [ "${MTC_ALLOW_LIVE:-0}" = "1" ] && [ -n "${MTC_LIVE_BROKER:-}" ]; then
  $MTC --config "$CONFIG" live --data "$DATA" --broker "$MTC_LIVE_BROKER"
fi

# 3. Report to Discord.
REPORT=$($MTC report --db state/paper.db; [ -f state/live.db ] && $MTC report --db state/live.db || true)
.venv/bin/python -c 'import sys; from mtc.alerts import Alerter; Alerter().send("Daily report\n" + sys.stdin.read())' <<< "$REPORT"
