"""High-EV auto trader: buy Kalshi game lines whose price is far below the sharp-book fair value.

How a bet is chosen (every step must pass):
1. Fair probability: Pinnacle odds from The Odds API with the bookmaker margin removed
   (`ev_finder`). Only games that have not started (in-play lines go stale fast).
2. EV uses the same formula as Grok's Thorp prompt: payout = 1 / cost, where cost is the Kalshi
   ask plus the taker fee; EV = fair x payout - 1. Default minimum: 25%.
3. EV above 60% (configurable) is treated as a wrong match or stale line, logged "suspect", skipped.
4. The ask is re-read from the live order book right before betting.
5. Grok check: Grok gets the bet with its Thorp instructions and must answer BET (or BET SMALLER,
   which halves the stake). In live mode a missing XAI_API_KEY means no bet.
6. Size: 1/3 Kelly, capped at 5% of bankroll, the max stake per bet ($1 default) and what is left
   of the daily cap ($5 default). One bet per market, ever.
7. Live only with --live AND ARB_ENABLE_LIVE=yes; the kill switch and a daily loss limit apply.

  python -m kalshi_bot ev-trade                 # one paper pass
  python -m kalshi_bot ev-trade --every 60      # repeat every 60 minutes
  python -m kalshi_bot ev-trade --live          # real orders (needs ARB_ENABLE_LIVE=yes)

The Odds API free tier is 500 credits a month; one pass costs 3 credits per sport with games.
"""
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone

import requests

from . import ev_finder
from .arb import ET, KILL_ENV, LIVE_ENV, kalshi_book, kalshi_get, kalshi_order, live_enabled
from .matcher import LEAGUES, WOMENS_LEAGUES

XAI_URL = "https://api.x.ai/v1/chat/completions"
DEFAULT_LEAGUES = ("nfl", "ncaaf", "nba", "ncaamb")
SCHEMA = """
CREATE TABLE IF NOT EXISTS ev_bets (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, event TEXT, market TEXT, side TEXT, title TEXT,
  price REAL, cost_per REAL, fair REAL, ev REAL, n INTEGER, stake REAL, grok TEXT,
  status TEXT, detail TEXT, result TEXT, pnl REAL);
"""


def kalshi_fee_total(n, p, coef=0.07):
    """Kalshi taker fee for n contracts at price p, rounded up to the cent."""
    return math.ceil(round(coef * n * p * (1 - p) * 100, 6)) / 100


@dataclass
class EVConfig:
    min_ev: float = 0.25
    max_plausible_ev: float = 0.60
    max_stake: float = 1.0
    daily_cap: float = 5.0
    daily_loss_limit: float = 5.0
    kelly_frac: float = 1 / 3
    bankroll_cap_frac: float = 0.05
    paper_bankroll: float = 100.0
    min_minutes_to_start: float = 10.0
    require_grok: bool = True
    grok_model: str = "grok-4"
    leagues: tuple = DEFAULT_LEAGUES
    kill_file: str = "data/KILL"
    live: bool = False

    @classmethod
    def from_env(cls, **over):
        env = {"min_ev": "ARB_EV_MIN", "max_plausible_ev": "ARB_EV_MAX_PLAUSIBLE", "max_stake": "ARB_EV_MAX_STAKE",
               "daily_cap": "ARB_EV_DAILY_CAP", "daily_loss_limit": "ARB_EV_DAILY_LOSS_LIMIT",
               "kelly_frac": "ARB_EV_KELLY_FRAC", "paper_bankroll": "ARB_EV_PAPER_BANKROLL",
               "min_minutes_to_start": "ARB_EV_MIN_MINUTES_TO_START"}
        kw = {}
        for name, var in env.items():
            if os.environ.get(var):
                kw[name] = float(os.environ[var])
        if os.environ.get("ARB_EV_REQUIRE_GROK"):
            kw["require_grok"] = os.environ["ARB_EV_REQUIRE_GROK"].strip().lower() in ("1", "yes", "true")
        if os.environ.get("GROK_MODEL"):
            kw["grok_model"] = os.environ["GROK_MODEL"]
        if os.environ.get("ARB_LEAGUES"):
            kw["leagues"] = tuple(x.strip() for x in os.environ["ARB_LEAGUES"].split(",") if x.strip())
        if os.environ.get("ARB_KILL_FILE"):
            kw["kill_file"] = os.environ["ARB_KILL_FILE"]
        kw.update({k: v for k, v in over.items() if v is not None})
        kw["leagues"] = tuple(l for l in kw.get("leagues", DEFAULT_LEAGUES) if l in LEAGUES and l not in WOMENS_LEAGUES)
        return cls(**{k: v for k, v in kw.items() if k in {f.name for f in fields(cls)}})


def series_for(leagues):
    """Kalshi series for game winner, spread and total in each league."""
    out = []
    for lg in leagues:
        for s in LEAGUES[lg][2]:
            base = s[:-4] if s.endswith("GAME") else s
            out += [base + "GAME", base + "SPREAD", base + "TOTAL"]
    return out


def ev_of(fair, cost):
    return fair / cost - 1


def kelly_fraction(fair, cost):
    payout = 1 / cost
    return max(0.0, (fair * payout - 1) / (payout - 1))


def stake_for(fair, cost, bankroll, cfg, left_today):
    return max(0.0, min(cfg.kelly_frac * kelly_fraction(fair, cost) * bankroll, cfg.bankroll_cap_frac * bankroll,
                        cfg.max_stake, left_today))


def contracts_for(stake, price):
    """Most contracts whose price plus rounded fee fits in the stake."""
    n = int(stake / price)
    while n > 0 and n * price + kalshi_fee_total(n, price) > stake + 1e-9:
        n -= 1
    return n


GROK_LINE = re.compile(r"EV:\s*([+-]?\d+(?:\.\d+)?)\s*%.*?\|\s*(BET SMALLER|BET|PASS)", re.I | re.S)


def grok_prompt():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("grok_thorp_prompt_short.md", "grok_thorp_prompt.md"):
        p = os.path.join(here, name)
        if os.path.exists(p):
            with open(p) as fh:
                return fh.read()
    return "You are a strict betting analyst. Line 1: EV: <x>% (range a% to b%) | PASS / BET / BET SMALLER | stake"


def parse_grok(text):
    """-> (verdict, ev_percent) from Grok's line 1, or (None, None)."""
    m = GROK_LINE.search(text or "")
    if not m:
        return None, None
    return m.group(2).upper(), float(m.group(1))


def ask_grok(bet_text, cfg, session=None, key=None):
    """Grok's verdict on one bet. -> (verdict, line1). verdict is None when Grok is not reachable."""
    key = key or os.environ.get("XAI_API_KEY", "")
    if not key:
        return None, "no XAI_API_KEY"
    s = session or requests
    try:
        r = s.post(XAI_URL, timeout=90, headers={"Authorization": f"Bearer {key}"}, json={
            "model": cfg.grok_model, "temperature": 0,
            "messages": [{"role": "system", "content": grok_prompt()},
                         {"role": "user", "content": bet_text}]})
        if r.status_code != 200:
            return None, f"Grok HTTP {r.status_code}"
        text = r.json()["choices"][0]["message"]["content"]
    except Exception as e:  # noqa: BLE001
        return None, f"Grok error {type(e).__name__}"
    verdict, _ = parse_grok(text)
    return verdict, (text.strip().splitlines() or [""])[0][:200]


@dataclass
class Candidate:
    event: str
    market: str
    side: str
    title: str
    price: float
    fair: float
    sport: str = ""
    commence: str = ""

    @property
    def cost(self):
        return self.price + 0.07 * self.price * (1 - self.price)

    @property
    def ev(self):
        return ev_of(self.fair, self.cost)

    def describe(self):
        return (f"Kalshi {self.market} ({self.title}), buy {self.side.upper()} at ${self.price:.2f} "
                f"(cost with fee ${self.cost:.3f}, payout {1 / self.cost:.2f}x). Devigged Pinnacle fair probability "
                f"{self.fair:.1%}. My EV estimate {self.ev:+.0%}. Game starts {self.commence}. "
                "Check that this is the same game and line, look for news (injuries, lineup) that would explain the gap, "
                "and rate it. Line 1 in your exact format.")


class EVTrader:
    def __init__(self, cfg: EVConfig, db="data/arb.sqlite", kalshi=None, session=None, odds=None, grok=None, log=print):
        if cfg.live and not live_enabled():
            raise RuntimeError(f"Live trading needs both --live and {LIVE_ENV}=yes in the environment. Staying out.")
        self.cfg, self.kalshi, self.log = cfg, kalshi, log
        self.mode = "live" if cfg.live else "paper"
        os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
        self.db = sqlite3.connect(db)
        self.db.executescript(SCHEMA)
        self.s = session or requests.Session()
        self.odds = odds or (lambda sport: ev_finder.fetch_sharp(sport, session=self.s))
        self.grok = grok or (lambda text: ask_grok(text, cfg, self.s))

    # ---- safety state
    def killed(self):
        return os.path.exists(self.cfg.kill_file) or os.environ.get(KILL_ENV, "").strip().lower() in ("1", "yes", "true")

    def _day_start(self):
        return datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def spent_today(self):
        return self.db.execute("SELECT COALESCE(SUM(stake),0) FROM ev_bets WHERE mode=? AND ts>=? AND status IN ('paper','filled')",
                               (self.mode, self._day_start())).fetchone()[0]

    def loss_today(self):
        return -self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM ev_bets WHERE mode=? AND ts>=? AND pnl < 0",
                                (self.mode, self._day_start())).fetchone()[0]

    def already_bet(self, market):
        return self.db.execute("SELECT 1 FROM ev_bets WHERE market=? AND mode=? AND status IN ('paper','filled')",
                               (market, self.mode)).fetchone() is not None

    def bankroll(self):
        if self.cfg.live:
            return self.kalshi.balance_cents() / 100
        return self.cfg.paper_bankroll

    def record(self, c, status, detail="", n=0, stake=0.0, grok=""):
        self.db.execute("INSERT INTO ev_bets (ts,mode,event,market,side,title,price,cost_per,fair,ev,n,stake,grok,status,detail) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), self.mode, c.event, c.market, c.side, c.title, c.price, c.cost, c.fair, c.ev,
                         n, stake, grok, status, detail))
        self.db.commit()

    # ---- settlement (so the daily loss limit sees real results)
    def settle(self):
        open_ = self.db.execute("SELECT id, market, side, n, stake FROM ev_bets WHERE status IN ('paper','filled') "
                                "AND result IS NULL").fetchall()
        for i, market, side, n, stake in open_:
            try:
                m = (kalshi_get(self.s, f"/markets/{market}") or {}).get("market") or {}
            except Exception:  # noqa: BLE001
                continue
            if m.get("status") not in ("finalized", "settled"):
                continue
            res = m.get("result") or ""
            if res in ("yes", "no"):
                pnl = (n - stake) if res == side else -stake
                self.db.execute("UPDATE ev_bets SET result=?, pnl=? WHERE id=?", (res, round(pnl, 2), i))
            else:
                self.db.execute("UPDATE ev_bets SET result=? WHERE id=?", (f"void? '{res}'", i))
        self.db.commit()

    # ---- finding candidates
    def candidates(self, now=None):
        now = now or datetime.now(timezone.utc)
        events = []
        for s in series_for(self.cfg.leagues):
            try:
                evs = (kalshi_get(self.s, "/events", {"series_ticker": s, "status": "open", "limit": 200,
                                                       "with_nested_markets": "true"}) or {}).get("events", [])
            except Exception as e:  # noqa: BLE001
                self.log(f"[ev] Kalshi {s}: {type(e).__name__}")
                continue
            for e in evs:
                e.setdefault("series_ticker", s)
            events += evs
        lines = []
        for sport in ev_finder.sports_in(events):
            try:
                lines += self.odds(sport)
            except Exception as e:  # noqa: BLE001
                self.log(f"[ev] sharp lines {sport}: {type(e).__name__} {str(e)[:120]}")
        cutoff = now + timedelta(minutes=self.cfg.min_minutes_to_start)
        upcoming = [l for l in lines if l.commence > cutoff]       # never bet games already started
        starts = {}
        for l in upcoming:
            starts.setdefault((l.home, l.away), l.commence)
        legs = ev_finder.find_ev_legs(events, upcoming, min_edge=-1.0)
        titles = {m["ticker"]: (m.get("yes_sub_title") or m.get("title") or "") for e in events for m in e.get("markets", [])}
        out = [Candidate(l.event_ticker, l.market_ticker, l.side, titles.get(l.market_ticker, ""), l.price_c / 100, l.fair)
               for l in legs]
        self.log(f"[ev] {len(events)} Kalshi events, {len(lines)} sharp lines ({len(upcoming)} not started), "
                 f"{len(out)} matched sides")
        return [c for c in out if c.ev >= self.cfg.min_ev]

    def live_price(self, c):
        """Best ask for this side right now, from the order book."""
        book = kalshi_book(self.s, c.market).get(c.side) or []
        return book[0].price if book else None

    # ---- one pass
    def scan_once(self):
        if self.killed():
            self.log("[KILL] kill switch is on; no bets.")
            return 0
        self.settle()
        placed = 0
        for c in sorted(self.candidates(), key=lambda c: -c.ev):
            if self.already_bet(c.market):
                continue
            if c.ev > self.cfg.max_plausible_ev:
                self.record(c, "suspect", f"EV {c.ev:+.0%} is above {self.cfg.max_plausible_ev:.0%}: likely wrong match or stale line")
                self.log(f"[ev suspect] {c.market} {c.side.upper()} EV {c.ev:+.0%}: skipped")
                continue
            px = self.live_price(c)
            if px is None:
                continue
            c.price = px
            if c.ev < self.cfg.min_ev:
                continue
            if self.loss_today() >= self.cfg.daily_loss_limit:
                self.log(f"[ev] daily loss limit ${self.cfg.daily_loss_limit:.2f} reached; no more bets today")
                break
            left = self.cfg.daily_cap - self.spent_today()
            if left <= 0:
                self.log(f"[ev] daily cap ${self.cfg.daily_cap:.2f} reached")
                break
            verdict, line1 = self.grok(c.describe())
            if verdict is None:
                if self.cfg.require_grok and self.cfg.live:
                    self.record(c, "no_grok", line1)
                    self.log(f"[ev] {c.market}: Grok check unavailable ({line1}); not betting")
                    continue
                line1 = f"Grok not checked ({line1})"
            elif verdict == "PASS":
                self.record(c, "grok_pass", line1, grok=line1)
                self.log(f"[ev] {c.market} {c.side.upper()} EV {c.ev:+.0%}: Grok says PASS")
                continue
            stake = stake_for(c.fair, c.cost, self.bankroll(), self.cfg, left)
            if verdict == "BET SMALLER":
                stake /= 2
            n = contracts_for(stake, c.price)
            if n < 1:
                self.record(c, "too_small", f"stake ${stake:.2f} buys no contract at ${c.price:.2f}", grok=line1)
                continue
            cost = round(n * c.price + kalshi_fee_total(n, c.price), 2)
            if ev_of(c.fair, cost / n) < self.cfg.min_ev:            # fee rounding on small orders
                self.record(c, "fee_rounding", f"EV after rounded fee {ev_of(c.fair, cost / n):+.0%}", grok=line1)
                continue
            msg = (f"{c.market} ({c.title}) buy {c.side.upper()} x{n} @ ${c.price:.2f} = ${cost:.2f}, "
                   f"fair {c.fair:.1%}, EV {c.ev:+.0%} | {line1}")
            if not self.cfg.live:
                self.record(c, "paper", "", n, cost, line1)
                self.log(f"[paper] EV BET {msg}")
                placed += 1
                continue
            if self.killed():
                self.log("[KILL] kill switch is on; stopping.")
                break
            try:
                got, _ = kalshi_order(self.kalshi, c.market, "buy", c.side, n, c.price, "fill_or_kill")
            except Exception as e:  # noqa: BLE001
                self.record(c, "error", f"{type(e).__name__}", n, 0, line1)
                self.log(f"[live] EV order failed {c.market}: {type(e).__name__}")
                continue
            if got >= n:
                self.record(c, "filled", "", n, cost, line1)
                self.log(f"[live] EV BET FILLED {msg}")
                placed += 1
            else:
                self.record(c, "not_filled", f"filled {got:g}/{n}", n, 0, line1)
                self.log(f"[live] EV not filled {msg}")
        return placed

    def run(self, every_minutes=None, minutes=None):
        end = time.time() + minutes * 60 if minutes else None
        self.log(f"[ev start] mode={self.mode} min EV {self.cfg.min_ev:.0%} max stake ${self.cfg.max_stake:.2f} "
                 f"daily cap ${self.cfg.daily_cap:.2f} leagues {','.join(self.cfg.leagues)} grok "
                 f"{'required' if self.cfg.require_grok else 'optional'}")
        while True:
            self.scan_once()
            if not every_minutes or (end and time.time() >= end) or self.killed():
                return
            time.sleep(every_minutes * 60)
