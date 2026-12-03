#!/bin/bash
# Scheduled arb run for YOUR computer. Paper by default.
# Live needs BOTH the --live flag and ARB_ENABLE_LIVE=yes, plus your API keys (see .env.example).
#   crontab -e   (example: 7:00 and 16:00 every day, machine clock in your time zone)
#   0 7,16 * * *  cd /path/to/bet && ./run_morning_arb.sh >> data/morning_arb.log 2>&1
# Stop everything at once:  touch data/KILL
cd "$(dirname "$0")" || exit 1
[ -f .env ] && { set -a; . ./.env; set +a; }
mkdir -p data
echo "=== $(date) ==="
# Small limits on purpose. Raise them only after many live fills match the paper results.
python -u -m kalshi_bot arb --minutes 15 --max-contracts 3 --max-cost 3 "$@"
python -m kalshi_bot paper-report
