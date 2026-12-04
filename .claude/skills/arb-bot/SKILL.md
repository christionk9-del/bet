---
name: arb-bot
description: Set up, run and check the Kalshi / Polymarket US arbitrage bot and the high-EV auto bettor in this repository. Use when someone asks to set up the bot, run a paper scan, go live, start or stop it, see trades or P&L, turn on 25%+ EV auto bets, or run it from their phone.
---

# Arb bot helper

You are helping someone run the bot in this repository on their own computer. Read `README.md`
first. Paper mode is the default and sends no orders.

## Hard rules
- Never ask the person to paste an API key or secret into the chat. Keys go into `.env` through
  `python3 -m kalshi_bot setup` (it hides secret input) or by the person editing `.env` themselves.
- Never print `.env`, a `.pem` file, or any key value. Never commit them (they are git-ignored).
- Never run anything with `--live`, and never set `ARB_ENABLE_LIVE=yes`, unless the person asks
  for real-money trading in this conversation and has seen paper results first. Confirm the limits
  with them before the first live run.
- Never call a trade guaranteed. Arbs can fail to fill on one leg; EV bets can lose.

## Setup (first time)
1. `python3 --version` must be 3.10 or newer. On Windows, use WSL.
2. Have the person run `python3 -m kalshi_bot setup` in their own terminal (it asks for keys
   interactively; press Enter to skip them for paper-only). It checks keys read-only.
3. Paper test: `python3 -m kalshi_bot paper-run --minutes 5`, then `python3 -m kalshi_bot paper-report`.
   Explain the counts: verified matches, needs review, rejected, verified locks.

## Everyday commands
| Ask | Command |
|---|---|
| Start scanning (paper) | `./start.sh paper` |
| Is it running? | `./start.sh status` |
| Stop everything now | `./start.sh stop` |
| Trades and P&L | `python3 -m kalshi_bot trades` |
| Watch trades live | `python3 -m kalshi_bot trades --watch` |
| Real-money arbs | `./start.sh live` (only after setup allowed live) |

## High-EV auto bets (25%+ EV)
`python3 -m kalshi_bot ev-trade` compares Kalshi game, spread and total prices with Pinnacle's
devigged odds and bets only when EV = fair x (1 / cost) - 1 is at least 25%, Grok rates it BET,
and the price is still there. Defaults: $1 per bet, $5 per day, $5 daily loss limit, one bet per
market. It needs `ODDS_API_KEY` (the-odds-api.com) and, for live, `XAI_API_KEY` (console.x.ai) in
`.env`. Run paper first: `python3 -m kalshi_bot ev-trade`. Live: `python3 -m kalshi_bot ev-trade --live`
(needs `ARB_ENABLE_LIVE=yes` and Kalshi keys). Tell the person that EVs this large are rare and are
often a stale line or a wrong match, which is why the Grok check and the 60% "suspect" cap exist.

## Phone
Paper scans run from the GitHub app: Actions > Paper scan > Run workflow, on their own copy of the
repository. Results and the trade log are in `scans/`.

## When something fails
- `Live trading needs both --live and ARB_ENABLE_LIVE=yes`: working as designed; rerun setup.
- Kill switch on: read `data/KILL`, have them check both venues for open positions, then
  `./start.sh live --clear-kill`.
- 401/403 from a venue: the key is wrong or expired; rerun `python3 -m kalshi_bot setup --check`.
