#!/bin/bash
# One command to run the bot.  First time: python3 -m kalshi_bot setup
#
#   ./start.sh paper          scan in the background, no orders (default)
#   ./start.sh live           real orders in the background (needs keys and ARB_ENABLE_LIVE=yes in .env)
#   ./start.sh once paper     one 15-minute run in the foreground (what the schedule uses)
#   ./start.sh once live
#   ./start.sh stop           stop now: blocks all orders, then ends the background run
#   ./start.sh status         is it running, last log lines, kill switch state
#   ./start.sh live --clear-kill   start again after the bot tripped its own kill switch (read why first)
set -u
cd "$(dirname "$0")" || exit 1
PY="${PYTHON:-python3}"
ENV_FILE="${BOT_ENV_FILE:-.env}"
DATA="${BOT_DATA_DIR:-data}"
PID="$DATA/arb.pid"
LOG="$DATA/arb.log"
STOP_NOTE="stopped by ./start.sh stop"
mkdir -p "$DATA"

if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
export BOT_ENV_FILE="$ENV_FILE"
KILL="${ARB_KILL_FILE:-$DATA/KILL}"
export ARB_KILL_FILE="$KILL"

running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

clear_kill_file() { [ -f "$KILL" ] && mv -f "$KILL" "$KILL.cleared"; return 0; }

check_kill() {   # $1 = --clear-kill or empty
  [ -f "$KILL" ] || return 0
  if grep -q "$STOP_NOTE" "$KILL"; then clear_kill_file; return 0; fi
  echo "The bot tripped its kill switch:"; sed 's/^/  /' "$KILL"
  if [ "${1:-}" = "--clear-kill" ]; then
    echo "Clearing it because you passed --clear-kill. Check both venues for open positions first."
    clear_kill_file; return 0
  fi
  echo "Check both venues for open positions, then run again with --clear-kill."; exit 1
}

check_live() {
  if [ "${ARB_ENABLE_LIVE:-no}" != "yes" ]; then
    echo "Live is OFF (ARB_ENABLE_LIVE is not yes in $ENV_FILE). Run: $PY -m kalshi_bot setup"; exit 1
  fi
  for v in KALSHI_KEY_ID KALSHI_PRIVATE_KEY_PATH POLYMARKET_KEY_ID POLYMARKET_SECRET_KEY; do
    if [ -z "${!v:-}" ]; then echo "Missing $v in $ENV_FILE. Run: $PY -m kalshi_bot setup"; exit 1; fi
  done
}

live_flag() { if [ "$1" = "live" ]; then echo "--live"; fi; }

case "${1:-paper}" in
  paper|live)
    MODE="${1:-paper}"
    if running; then echo "Already running (pid $(cat "$PID")). ./start.sh stop first."; exit 1; fi
    check_kill "${2:-}"
    if [ "$MODE" = "live" ]; then
      check_live
      echo "LIVE: real orders. Limits: \$${ARB_MAX_COST:-20}/arb, \$${ARB_DAILY_LOSS_LIMIT:-10} daily loss. Stop: ./start.sh stop"
    fi
    FLAG="$(live_flag "$MODE")"
    nohup bash -c "while [ ! -f '$KILL' ]; do
        '$PY' -u -m kalshi_bot arb $FLAG >> '$LOG' 2>&1
        [ -f '$KILL' ] && break
        echo \"\$(date -u) bot exited, restarting in 10s\" >> '$LOG'; sleep 10
      done" > /dev/null 2>&1 &
    echo $! > "$PID"
    echo "Started $MODE (pid $!). Log: $LOG   Report: $PY -m kalshi_bot paper-report"
    ;;
  once)
    MODE="${2:-paper}"
    case "$MODE" in paper|live) ;; *) echo "usage: ./start.sh once paper|live"; exit 2;; esac
    check_kill "${3:-}"
    if [ "$MODE" = "live" ]; then check_live; fi
    echo "=== $(date) once $MODE ==="
    "$PY" -u -m kalshi_bot arb --minutes 15 $(live_flag "$MODE")
    "$PY" -m kalshi_bot paper-report
    ;;
  stop)
    echo "$(date -u +%FT%TZ) $STOP_NOTE" > "$KILL"          # the bot checks this before every order
    if running; then
      P=$(cat "$PID"); pkill -P "$P" 2>/dev/null; kill "$P" 2>/dev/null
      echo "Stopped (pid $P). No orders can go out."
    else
      echo "Not running. Orders stay blocked until the next ./start.sh."
    fi
    : > "$PID"
    ;;
  status)
    if running; then echo "Running (pid $(cat "$PID"))"; else echo "Not running"; fi
    echo "Live switch: ${ARB_ENABLE_LIVE:-no}"
    if [ -f "$KILL" ]; then echo "Kill switch: ON"; sed 's/^/  /' "$KILL"; else echo "Kill switch: off"; fi
    if [ -f "$LOG" ]; then echo "--- last log lines"; tail -n 8 "$LOG"; fi
    ;;
  *)
    sed -n '2,11p' "$0"; exit 2
    ;;
esac
