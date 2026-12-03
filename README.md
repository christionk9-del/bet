# Kalshi / Polymarket US arbitrage scanner

Looks for the same game listed on both [Kalshi](https://kalshi.com) and
[Polymarket US](https://polymarket.us) at prices that add up to less than $1.00 after fees.
If "team A wins" costs 46 cents on one venue and "team A does not win" costs 50 cents on the
other, the pair pays $1.00 whatever happens, so the 4 cents (minus fees) is locked in.

**It runs in paper mode by default: it reads prices and logs what it would do, and sends no
orders.** Read the [risks](#risks) before turning live mode on. No lock is guaranteed.

## What it does

1. Pulls open game-winner markets from both venues (public data, no keys needed) for four
   leagues by default: **NFL, college football, NBA and men's college basketball**. Change the
   list with `ARB_LEAGUES` (league ids from `LEAGUES` in `kalshi_bot/matcher.py`).
   **Men's sports only:** women's leagues are dropped from the list even if you add them, and any
   game whose league, title or team names mark it as women's (for example "(W)") is rejected.
2. Matches games with a strict matcher (`kalshi_bot/matcher.py`). A pair is only **verified** when
   every check passes:
   - **Sport and league** are known on both venues from an explicit map, and are the same.
     Unknown sport on either side is never a match.
   - **Start times** are within a tolerance (3 hours by default).
   - **Both teams** match on the full normalized name or a curated alias. A shared city is not
     a match ("Brisbane Heat" is not "Brisbane Bullets").
   - **Settlement terms** read from each venue's rule text agree: regulation time or overtime,
     how draws settle, the reschedule window, and what happens when a game is voided.
   - **The two legs are complementary:** one pays exactly when the other loses.
   Pairs that pass the hard checks but cannot be fully verified (a partial team name, rule
   text the parser cannot read) are marked **needs review**. They are logged and never traded.
3. Prices each verified pair from both order books. An arb is flagged only when the cost of
   one contract on each side, plus both venues' fees, plus a slippage allowance, is under $1.00.
   Both legs always get the same number of contracts, limited by the thinner book.
4. In live mode only, places both legs and manages the risk (see [Live mode](#live-mode)).

Edges larger than 8 cents per pair are treated as a wrong match, logged as "suspect" and skipped.

## Setup

```bash
git clone https://github.com/christionk9-del/bet && cd bet
pip install -r requirements.txt pytest
python -m pytest -q tests          # all tests should pass
```

Python 3.10 or newer.

## Paper mode (default)

```bash
python -m kalshi_bot paper-run --minutes 10    # scan, log every candidate and why it passed or failed
python -m kalshi_bot paper-report              # summary of everything logged so far
python -m kalshi_bot arb --minutes 10          # same scan, quieter log
```

`paper-run` writes to `data/arb.sqlite`: every game it compared with the reason it was verified,
sent to review or rejected, and every priced opportunity. `paper-report` prints:

- games checked, verified matches, needs-review, rejected (with the check that failed)
- verified locks seen, and how many were still there one second later
- estimated P&L after fees and slippage on the locks that held

A **verified lock** means the matcher checked both legs' settlement terms as complementary and
the prices cleared $1.00 after costs. Paper fills are estimates: nothing confirms the size was
really available.

## Live mode

Live trading sends real orders with real money. It needs all of these:

1. API keys for both venues in environment variables (see [`.env.example`](.env.example)).
   Keys are read from the environment only and are never printed or logged.
2. The `--live` flag **and** `ARB_ENABLE_LIVE=yes`. Either one alone does nothing.

```bash
cp .env.example .env      # fill in your own values; .env is git-ignored
set -a; . ./.env; set +a
ARB_ENABLE_LIVE=yes python -m kalshi_bot arb --live --max-contracts 3 --max-cost 3
```

Safety controls (all configurable, defaults in `.env.example`):

| Control | Default | What it does |
|---|---|---|
| Max stake per arb (`ARB_MAX_COST`) | $20 | Cap on both legs of one trade |
| Max open exposure (`ARB_MAX_OPEN_EXPOSURE`) | $100 | Cap on filled trades whose games have not settled |
| Daily stake cap (`ARB_DAILY_COST_CAP`) | $200 | Cap on total staked per day |
| Daily loss limit (`ARB_DAILY_LOSS_LIMIT`) | $10 | Live trading stops for the day after this much realized loss |
| Second-leg timeout (`ARB_LEG_TIMEOUT_S`) | 5 s | If leg two is not filled in time, leg one is sold back |
| Kill switch | off | `touch data/KILL` or `ARB_KILL=1` stops all orders and the bot |

Both legs are fill-or-kill limit orders, the thinner book first. If the second leg does not
fill, the first is sold back with immediate-or-cancel orders at falling prices, and the sale is
checked against the venue's reported fill count. If the sale cannot be confirmed, the bot trips
the kill switch and tells you which contracts are still open so you can close them by hand.

Start with the smallest sizes. Raise limits only after many live fills match the paper results.

## Environment variables

| Variable | Needed for | Meaning |
|---|---|---|
| `KALSHI_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH` | live | Kalshi API key id and path to its private key file |
| `POLYMARKET_KEY_ID`, `POLYMARKET_SECRET_KEY` | live | Polymarket US API key id and Ed25519 secret |
| `ARB_ENABLE_LIVE` | live | Must be `yes`, together with `--live` |
| `ARB_KILL`, `ARB_KILL_FILE` | optional | Kill switch |
| `ARB_MAX_COST`, `ARB_MAX_CONTRACTS`, `ARB_MAX_OPEN_EXPOSURE`, `ARB_DAILY_COST_CAP`, `ARB_DAILY_LOSS_LIMIT`, `ARB_LEG_TIMEOUT_S` | optional | Limits |
| `ARB_LEAGUES` | optional | Leagues to scan, comma-separated. Default `nfl,ncaaf,nba,ncaamb` |
| `ARB_MIN_EDGE`, `ARB_SLIPPAGE`, `ARB_START_TOLERANCE_HOURS` | optional | Pricing and matching thresholds |
| `ARB_KALSHI_TAKER`, `ARB_PM_TAKER`, `ARB_PM_REBATE_FRAC` | optional | Fee schedule |
| `ODDS_API_KEY` | optional | Sportsbook arb scanner (`oddsapi-arbs`) |

## Fees

- Kalshi taker fee: `0.07 x contracts x p x (1 - p)`, rounded up to the cent per order.
- Polymarket US taker fee: `0.0695 x contracts x p x (1 - p)`, with a 70% taker rebate through
  2026-12-31.

Both schedules are settings, not constants. Fees change: check each venue's current schedule and
update the `ARB_*` values before trusting any number this prints.

## Risks

- **Fills.** Prices move in milliseconds. One leg can fill and the other not; getting out of the
  filled leg costs money. Paper results overstate what live trading gets.
- **Fees.** Fees take most of a small edge, and rounding hits small orders hardest. A fee change
  or the end of a rebate can turn a logged arb into a loss.
- **Settlement-rule differences.** The matcher reads the rule text, but it reads keywords. Two
  venues can settle the same game differently (overtime, draws, retirements, postponements,
  voids). When a game is voided, each venue pays its own "fair price", and the two may not add up
  to $1.00. Read both markets' rules yourself before trading a league for the first time.
- **NFL ties.** An NFL pair is only treated as complementary because both venues currently settle
  a tie at $0.50 per side. The matcher checks that wording on every scan, and rejects the pair if
  either venue's rule changes.
- **Wrong matches.** The matcher is strict, and regression tests cover the mismatches found so
  far, but a new league, a renamed team or a changed API field can produce a pair it has not seen.
- **Account limits.** Venues can limit, suspend or close accounts, cap order sizes, or delay
  withdrawals. Money sitting on two venues is exposed to both.
- **Jurisdiction and terms of service.** Whether you may use each venue, and whether automated
  trading is allowed, depends on where you live and on each venue's terms. Checking that is your
  job.
- **Software.** This is unaudited hobby code. It has tests, not guarantees.

Nothing here is financial advice. Paper results so far have found very few real arbs: matched
game-winner pairs usually cost 99 to 100.5 cents before fees.

## Adding a league

Edit `LEAGUES` in `kalshi_bot/matcher.py`: the sport, whether a draw is possible, the Kalshi
series ticker and the Polymarket slug prefix. If Kalshi labels teams by city in that league, add
a `TEAM_ALIASES` table. Then run a paper scan and read the `[candidate]` lines before trusting it.

## Layout

| Path | What |
|---|---|
| `kalshi_bot/matcher.py` | League map, team-name matching, settlement-term parser, the match checks |
| `kalshi_bot/arb.py` | Order books, fee math, pricing, live execution and safety, reports |
| `kalshi_bot/oddsapi_arbs.py` | Separate sportsbook arb scanner on The Odds API |
| `tests/` | `test_matcher.py` (matching regressions), `test_safety.py` (live safety), `test_arb.py` (fees, pricing) |
| `scripts/hourly_scan.py` | Scheduled paper scan that writes `scans/latest.md` |
| `docs/RESEARCH.md` | Earlier research in this repo: backtests, EV finder, up/down and combo studies |
| `.claude/skills/thorp-bot/` | Kelly / expected-value bet-sizing helper |

## License

All rights reserved (see [LICENSE](LICENSE)). The code is public to read, but you may not copy,
change, share or use it without the owner's written permission. It comes with no warranty.
