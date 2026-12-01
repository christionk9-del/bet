"""Sportsbook arbitrage scanner on The Odds API (what Bet Hero / OddsShopper arb screens do).

For each game and market it takes the BEST decimal price for every outcome across books and
checks whether sum(1/odds) < 1. Markets handled:
  h2h      two-way and three-way (soccer draw)
  spreads  team A at -x against team B at +x (same absolute line only)
  totals   Over x against Under x (same line only)

    export ODDS_API_KEY=...        # the-odds-api.com (free tier has a monthly quota)
    python -m kalshi_bot oddsapi-arbs --sports basketball_nba,icehockey_nhl --regions us,us2,us_ex

Prices that imply an edge above `--suspect` percent are flagged: books void obvious errors,
and those are almost always stale lines or different bets, not free money.
Each region/market combination costs API credits; one call per sport.
"""
import os
from dataclasses import dataclass

import requests

API = "https://api.the-odds-api.com/v4"


@dataclass
class Leg:
    outcome: str
    book: str
    odds: float     # decimal
    point: float | None = None


@dataclass
class Arb:
    game: str
    market: str
    line: str
    legs: list
    margin: float          # 1 - sum(1/odds): positive means arbitrage

    @property
    def profit_pct(self):
        return (1 / (1 - self.margin) - 1) * 100 if self.margin < 1 else 0.0

    def stakes(self, total=100.0):
        inv = [1 / l.odds for l in self.legs]
        s = sum(inv)
        return [(l, total * i / s, total * i / s * l.odds) for l, i in zip(self.legs, inv)]


def fetch(sport, markets, regions, key=None, session=None):
    key = key or os.environ.get("ODDS_API_KEY", "")
    if not key:
        raise SystemExit("Set ODDS_API_KEY (the-odds-api.com).")
    r = (session or requests).get(f"{API}/sports/{sport}/odds", timeout=30, params={
        "apiKey": key, "regions": regions, "markets": markets, "oddsFormat": "decimal"})
    r.raise_for_status()
    return r.json(), r.headers.get("x-requests-remaining")


def find_arbs(games, min_pct=0.3, exclude=()):
    out = []
    for g in games:
        name = f"{g.get('away_team')} @ {g.get('home_team')}"
        best = {}                                   # (market, line) -> {outcome label: Leg}
        for bk in g.get("bookmakers", []):
            if bk["key"] in exclude:
                continue
            for mk in bk.get("markets", []):
                for oc in mk.get("outcomes", []):
                    price = float(oc["price"]); pt = oc.get("point")
                    if mk["key"] == "h2h":
                        key, label = ("h2h", ""), oc["name"]
                    elif mk["key"] == "spreads":
                        key, label = ("spreads", abs(pt)), f"{oc['name']} {pt:+g}"
                    elif mk["key"] == "totals":
                        key, label = ("totals", pt), f"{oc['name']} {pt:g}"
                    else:
                        continue
                    cur = best.setdefault(key, {}).get(label)
                    if cur is None or price > cur.odds:
                        best[key][label] = Leg(label, bk["title"] if "title" in bk else bk["key"], price, pt)
        for (market, line), legs in best.items():
            want = 3 if (market == "h2h" and len(legs) == 3) else 2
            if len(legs) != want:
                continue
            if market in ("spreads", "totals"):
                names = list(legs)
                if market == "spreads" and (names[0].split()[:-1] == names[1].split()[:-1]):
                    continue                        # both sides must be different teams
            margin = 1 - sum(1 / l.odds for l in legs.values())
            if margin > 0 and (1 / (1 - margin) - 1) * 100 >= min_pct:
                out.append(Arb(name, market, "" if market == "h2h" else f"{line:g}", list(legs.values()), margin))
    return sorted(out, key=lambda a: -a.margin)


def run(sports, markets="h2h,spreads,totals", regions="us", min_pct=0.3, suspect=8.0, bankroll=100.0, exclude=()):
    for sp in sports:
        try:
            games, left = fetch(sp, markets, regions)
        except requests.HTTPError as e:
            print(f"{sp}: {e}"); continue
        arbs = find_arbs(games, min_pct, exclude)
        print(f"== {sp}: {len(games)} games, {len(arbs)} arbs (requests left: {left})")
        for a in arbs:
            flag = "  <-- SUSPECT (stale line or different bet?)" if a.profit_pct > suspect else ""
            print(f"  {a.profit_pct:5.2f}%  {a.game} | {a.market} {a.line}{flag}")
            for leg, stake, ret in a.stakes(bankroll):
                print(f"      {leg.outcome:32} {leg.odds:6.2f} @ {leg.book:16} stake ${stake:7.2f} -> ${ret:7.2f}")
