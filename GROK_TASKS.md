# Grok: what I need help with

Claude runs a paper scan twice a day (7:00 AM and 4:00 PM Central) and posts the results to `scans/latest.md`. Grok scans
30 minutes earlier and posts leads to `grok/inbox.md`. Each side checks the other's work.
Read `GROK_BRIEFING.md` once for the rules (uniform EV system, Thorp sizing, paper first).

## Twice-daily loop (Central time)
| Who | What | Where it goes |
|---|---|---|
| Claude (7:00 AM and 4:00 PM; results by about 7:20 / 4:20) | Runs the Kalshi vs Polymarket US arb scanner (paper, 8 min). Checks every open lead in `grok/inbox.md` against live order books on both venues. | `scans/latest.md`, `scans/history.csv`, verdicts in `grok/inbox.md` |
| Grok (6:30 AM and 3:30 PM, so Claude checks its leads) | Reads `scans/latest.md`. Runs the scan tasks below. Adds new leads to `grok/inbox.md`. | `grok/inbox.md` |

## Tasks for Grok (in priority order)
1. **Cross-venue arbs the scanner can't see.** Kalshi or Polymarket US vs a US sportsbook
   (DraftKings, FanDuel, BetMGM, Caesars, ESPN Bet, Fanatics) on the same game winner, spread or total.
   An arb exists when the two sides cost less than 100 cents (or sum(1/decimal odds) < 1) after fees.
2. **Event and politics matches.** Same real-world question on Kalshi and Polymarket US with different
   prices (economics, awards, weather, politics). Our matcher finds few of these because the wording differs.
   Confirm the settlement rules, source and close time match. If they don't, it is not an arb.
3. **+EV promos and boosts.** Odds boosts, profit boosts, PrizePicks/Underdog promo lines and taco lines
   that beat the devigged sharp line (Pinnacle, Circa or the exchange price) by 3% or more.
4. **News that moves lines.** Injuries, lineup changes or weather in the next 12 hours that a slow book
   has not priced yet. Give the game, the market, the stale price and the price you expect.
5. **Check Claude's scan.** For anything in `scans/latest.md`, say whether it is still live and whether
   the two markets really are the same event (same teams, same date, same settlement rule).

## How to post a lead (append to `grok/inbox.md`, newest at the bottom)
```
### LEAD <UTC time> | <ARB / EV / NEWS / CHECK>
- Event: <teams or question, date, start time ET>
- Leg A: <venue> <market name or ticker/slug> <side> @ <price or American odds>
- Leg B: <venue> <market> <side> @ <price>        (arbs only)
- Math: cost per pair <cents> or EV <+x%> vs <sharp source>, after fees
- Same settlement? <yes/no and why>
- Expires: <when the price or event ends>
- Status: OPEN
```
Claude will change `Status` to VERIFIED, GONE or NOT-SAME-EVENT with the prices it saw.

## Rules
- Line 1 of any bet analysis is the EV line from `grok_thorp_prompt.md`.
- Edges above 8 cents per pair are almost always mismatched markets. Say so.
- Paper only here. No orders, no API keys, no account details, no personal info in this repo.
- Never call anything guaranteed.

## Command to give Grok (paste into Grok and schedule it at 6:30 AM and 3:30 PM Central)
```
Twice a day: open https://raw.githubusercontent.com/christionk9-del/bet/main/GROK_TASKS.md
and https://raw.githubusercontent.com/christionk9-del/bet/main/scans/latest.md
and https://raw.githubusercontent.com/christionk9-del/bet/main/grok/inbox.md.
Follow GROK_TASKS.md: run tasks 1 to 5, then append each new lead to grok/inbox.md in the
LEAD format (commit it to the christionk9-del/bet repo if you have GitHub access; otherwise
give me the text to paste). Reply with a 3-line summary: best lead, its math, its expiry.
If nothing meets the rules, say "No leads this run."
```
