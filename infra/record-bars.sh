#!/bin/bash
# Append today's daily bars from Alpaca for every symbol in the config. Called by run-daily.sh.
# Needs APCA_API_KEY_ID / APCA_API_SECRET_KEY in /opt/mtc/env.
set -euo pipefail
DATA="${1:?usage: record-bars.sh DATA_DIR}"
ROOT=/opt/mtc
cd "$ROOT/engine"
CONFIG="${MTC_CONFIG:-$ROOT/engine/config/allocations.toml}"
SYMBOLS=$(.venv/bin/python -c "
import sys
from mtc import config
c = config.load(sys.argv[1])
print(','.join(sorted({s for st in c.strategies.values() for s in st.symbols})))
" "$CONFIG")
if [ -z "$SYMBOLS" ]; then echo "no symbols in $CONFIG"; exit 0; fi
.venv/bin/mtc --config "$CONFIG" alpaca-record --symbols "$SYMBOLS" --timeframe 1Day --data "$DATA" --feed "${MTC_ALPACA_FEED:-iex}"
