#!/bin/bash
# Keeps the Kalshi <-> Polymarket US arb scanner running (paper unless you pass --live).
# Start: nohup ./run_arb.sh &     Stop: pkill -f run_arb.sh; pkill -f "kalshi_bot arb"
cd "$(dirname "$0")"; mkdir -p data
while true; do
  python -u -m kalshi_bot arb "$@" >> data/arb.log 2>&1
  echo "$(date -u) arb exited with $?, restarting in 10s" >> data/arb.log
  sleep 10
done
