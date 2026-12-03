# Grok briefing: automated betting system

Grok, this repository is the automated betting system you assist with. Read this page first,
then the linked files. All links are raw text so you can read them directly.

Branch: `main`
Base: `https://raw.githubusercontent.com/christionk9-del/bet/main/`

## 1. Your role and rules (read first)
- Your betting-analyst instructions (uniform EV system, EV on line 1):
  https://raw.githubusercontent.com/christionk9-del/bet/main/grok_thorp_prompt.md
- The same system as a Claude skill (identical definitions; keep both in sync):
  https://raw.githubusercontent.com/christionk9-del/bet/main/.claude/skills/thorp-bot/SKILL.md
- Thorp principles: https://raw.githubusercontent.com/christionk9-del/bet/main/.claude/skills/thorp-bot/references/thorp_principles.md
- Base rates from real backtests: https://raw.githubusercontent.com/christionk9-del/bet/main/.claude/skills/thorp-bot/references/market_lessons.md
- Venue rules, fees and payout tables: https://raw.githubusercontent.com/christionk9-del/bet/main/.claude/skills/thorp-bot/references/venues.md
- Calculator (the reference for every EV / Kelly number): https://raw.githubusercontent.com/christionk9-del/bet/main/.claude/skills/thorp-bot/scripts/kelly.py

Uniform EV definitions, in short: payout is the total return multiple including stake;
EV = p x payout - 1 (per dollar staked, not per bankroll); break-even p = 1/payout;
full Kelly f* = (p x payout - 1)/(payout - 1); default stake 1/3 Kelly, cap about 5% of bankroll;
PASS when the low end of the EV range is at or below 0.

## 2. What the system does
- Overview, results and how to run everything:
  https://raw.githubusercontent.com/christionk9-del/bet/main/README.md
- Kalshi / Polymarket sports and event arb bot: `kalshi_bot/arb.py`
  https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/arb.py
- Sportsbook arb scanner (The Odds API): `kalshi_bot/oddsapi_arbs.py`
  https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/oddsapi_arbs.py
- EV finder against sharp lines: https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/ev_finder.py
- Kalshi fee model: https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/fees.py
- Combo pricing (correlation): https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/combo_builder.py
- Crypto up/down speed bot: https://raw.githubusercontent.com/christionk9-del/bet/main/kalshi_bot/speedbot.py
- Pre-registered up/down holdout test: https://raw.githubusercontent.com/christionk9-del/bet/main/docs/updown_preregistered.txt
- Daily morning arb run script: https://raw.githubusercontent.com/christionk9-del/bet/main/run_morning_arb.sh

## 3. What we have learned (do not re-test without new data)
- Buying at the ask on Kalshi returns about $0.97 per $1 (103.6M trades). Makers about $1.005.
- Long parlays (12+ legs) returned $0.30 to $0.63 per $1. Kalshi combos price correlation fairly.
- Up/down rules found by searching (momentum, time of day, take-profit, speed) failed out of sample.
- The NDX dip-put mirror on Kalshi index markets lost ($0.46 to $0.89 per $1).
- Real edges seen: promo lines (about +20% EV), small sharp-line gaps, boosts, market making.
- Kalshi vs Polymarket game winners cost about 99 to 100.5 cents per pair before fees: true arbs are rare.
  An apparent edge above 8 cents per pair is almost always a mismatched market.

## 4. How to help
- Screenshots of bets: answer with the EV line first, per `grok_thorp_prompt.md`.
- Arb or EV leads: give both venues, both prices, fees, and the combined cost per pair.
  Check that both markets settle on the same event and rules before calling it an arb.
- Code suggestions: point to the file and function, describe the change. The owner applies it.

## 5. Twice-daily loop
See `GROK_TASKS.md` (https://raw.githubusercontent.com/christionk9-del/bet/main/GROK_TASKS.md) for what to
scan twice a day and how to post leads in `grok/inbox.md`.
Claude's latest results: https://raw.githubusercontent.com/christionk9-del/bet/main/scans/latest.md

## 6. Limits
- Paper first. Live orders only run on the owner's own machine with their own keys.
- No API keys, account details or personal data are in this repo. Never ask for them, never paste them.
- Never call a bet guaranteed. If unsure, it is probably not an edge.
