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

## Setup (about 5 minutes)

You need Python 3.10 or newer, and for live trading a verified account and API key on each venue.
On Windows, use WSL (Windows Subsystem for Linux); `start.sh` is a bash script.

```bash
git clone https://github.com/christionk9-del/bet && cd bet
python3 -m kalshi_bot setup
```

The setup wizard:

1. checks Python and installs the packages it needs
2. asks for your API keys (press Enter to skip them and run paper-only):
   - **Kalshi:** kalshi.com > Account > API keys gives a key ID and a `.pem` file
   - **Polymarket US:** polymarket.us/developer gives a key ID and a secret (typed hidden)
3. checks each key with a **read-only balance request**: no orders
4. sets the leagues and starter limits ($3 per arb, $20 open exposure, $5 daily loss limit)
5. saves everything to `.env`, readable only by you and ignored by git. **Live stays OFF** unless
   both keys pass and you type `LIVE`
6. runs a 1-minute paper scan
7. can schedule runs at 7:00 and 16:00 every day with cron

Then:

```bash
./start.sh paper      # scan in the background, no orders
./start.sh status     # running?, kill switch, last log lines
./start.sh stop       # blocks all orders at once, then stops the bot
python3 -m kalshi_bot paper-report     # what it found
python3 -m kalshi_bot setup --check    # re-check your keys (read-only)
./start.sh live       # real orders (only after setup turned live on)
```

If the bot trips its own kill switch (for example an unwind it could not confirm), `start.sh`
refuses to start until you have checked both venues and run it with `--clear-kill`.

Developers: `pip install -r requirements.txt pytest && python -m pytest -q tests`.

## Run it from your phone

Paper scans run on GitHub's servers, so you need no computer and no API keys.

1. Install the **GitHub** app and sign in.
2. Open this repo > **Actions** > **Paper scan** > **Run workflow**. Pick the minutes and tap Run.
3. **Watch it live:** tap the running job, then the step "Scan (paper only)". Each priced pair
   prints as it happens; trades start with `TRADE`. Pick 30, 60 or 120 minutes for a longer watch.
4. When it finishes, the run's summary shows the scan and the **trade log with P&L**. The same log
   is in `scans/trades.md` (and `scans/trades.csv`).

The trade log keeps every trade across runs. When a game finishes, the next run checks Kalshi's
result and turns the trade's locked profit into realized P&L (a void is flagged to check by hand).
On your own computer: `python3 -m kalshi_bot trades` prints the same log, and
`python3 -m kalshi_bot trades --watch` shows each trade the moment the bot makes it, paper or live.

The same scan also runs by itself every day at 7:00 AM and 4:00 PM Central. To pause it:
Actions > Paper scan > "..." > Disable workflow. This path can never place an order: it has no
keys. Live trading still needs your own machine (see [Live mode](#live-mode)).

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

1. API keys for both venues, saved by `python3 -m kalshi_bot setup` into `.env` (or set as
   environment variables; see [`.env.example`](.env.example)). Keys are never printed or logged.
2. The `--live` flag **and** `ARB_ENABLE_LIVE=yes`. Either one alone does nothing.

```bash
python3 -m kalshi_bot setup   # enter keys, type LIVE when asked
./start.sh live
```

Safety controls (all configurable; the table shows the code defaults, and setup suggests smaller
starter limits):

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

## High-EV auto bets (25%+ EV)

```bash
python3 -m kalshi_bot ev-trade                # one paper pass: logs what it would bet
python3 -m kalshi_bot ev-trade --every 60     # repeat every hour
python3 -m kalshi_bot ev-trade --live         # real orders (needs ARB_ENABLE_LIVE=yes)
```

Separate from the arb bot. It buys a single Kalshi side (game winner, spread or total) when all of
these pass:

1. **Fair probability** from Pinnacle's odds with the bookmaker margin removed
   ([The Odds API](https://the-odds-api.com), `ODDS_API_KEY`). Games that have started are skipped.
2. **EV at least 25%**, using the same formula as the Grok Thorp prompt: cost = price + Kalshi fee,
   payout = 1 / cost, EV = fair x payout - 1. Re-checked against the live order book and the
   rounded fee right before the order.
3. **EV above 60% is skipped as "suspect"**: that big a gap is almost always a stale line or a
   wrong match, not free money.
4. **Grok's check:** Grok gets the bet with its Thorp instructions and must answer BET (BET
   SMALLER halves the stake). Live bets need `XAI_API_KEY` unless you set `ARB_EV_REQUIRE_GROK=no`.
5. **Size:** 1/3 Kelly, capped at 5% of your Kalshi balance, **$1 per bet** (`ARB_EV_MAX_STAKE`),
   **$5 per day** (`ARB_EV_DAILY_CAP`), and it stops for the day after **$5 of losses**
   (`ARB_EV_DAILY_LOSS_LIMIT`). One bet per market. The kill switch stops it too.

EV bets are not arbs: each one can lose. They show in the same trade log, marked as EV bets, with
P&L once the game settles. Odds API free tier: 500 credits a month, about 3 per sport per pass.

## Share it

Send people the link **https://github.com/christionk9-del/bet**. They:

1. Clone it and run `python3 -m kalshi_bot setup` (their own keys stay on their computer), or
2. Open the folder in [Claude Code](https://claude.com/claude-code) and say "set up the arb bot":
   the `arb-bot` skill in `.claude/skills/` walks them through setup, paper runs, live mode and
   the EV bettor without ever asking for keys in the chat.
3. For phone scans, they fork the repo and use the GitHub app button on their fork.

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
| `ODDS_API_KEY` | EV bets | Sharp odds for `ev-trade` and the sportsbook arb scanner (`oddsapi-arbs`) |
| `XAI_API_KEY`, `GROK_MODEL` | live EV bets | Grok's BET/PASS check before every EV bet |
| `ARB_EV_MIN`, `ARB_EV_MAX_STAKE`, `ARB_EV_DAILY_CAP`, `ARB_EV_DAILY_LOSS_LIMIT`, `ARB_EV_REQUIRE_GROK` | optional | EV bet threshold and limits (0.25, $1, $5, $5, yes) |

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
- **NFL ties.** An NFL moneyline can finish tied. Even when both venues' current wording pays $0.50 a side, that is an unhedged residual, not a locked $1. The matcher flags it and leaves the pair in review, so it is never traded live. If either venue's tie wording is missing or different, the pair is rejected.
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
| `scripts/hourly_scan.py` | Scheduled paper scan that writes `scans/latest.md` and the trade log |
| `kalshi_bot/ev_trader.py` | High-EV auto bettor: sharp-odds EV, Grok check, Kelly sizing, limits |
| `kalshi_bot/trade_log.py` | Trade log with P&L: `scans/trades.csv`, `scans/trades.md` |
| `docs/RESEARCH.md` | Earlier research in this repo: backtests, EV finder, up/down and combo studies |
| `.claude/skills/thorp-bot/` | Kelly / expected-value bet-sizing helper |

## License

Free for personal use (see [LICENSE](LICENSE)): you may run and change it for your own trading and
share unchanged copies or the link. Selling it, or running it as a paid service or for other
people's money, needs the owner's written permission. No warranty; not financial advice.
