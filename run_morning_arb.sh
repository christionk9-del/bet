#!/bin/bash
# Morning arb run for YOUR computer (needs your API keys). Paper by default; pass --live to trade.
#   crontab -e   (set your machine's time zone to America/Chicago, or convert 7:00 CT):
#   0 7 * * *  cd /path/to/Hill && ./run_morning_arb.sh --live >> data/morning_arb.log 2>&1
#
# Required for --live (put them in ~/.kalshi_env and chmod 600 it):
#   KALSHI_KEY_ID, KALSHI_PRIVATE_KEY_PATH, POLYMARKET_KEY_ID, POLYMARKET_SECRET_KEY
cd "$(dirname "$0")" || exit 1
[ -f "$HOME/.kalshi_env" ] && . "$HOME/.kalshi_env"
mkdir -p data
echo "=== $(date) ==="
# Tiny limits on purpose: 3 contracts / $3 per trade, $200/day cap in ArbConfig. Raise only after
# 20+ live fills match what the paper scan predicted.
python -u -m kalshi_bot arb --minutes 15 --max-contracts 3 --max-cost 3 "$@"
python -m kalshi_bot arb-report
