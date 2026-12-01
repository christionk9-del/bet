"""Kalshi <-> Polymarket US arbitrage bot (paper by default).

An arb is two contracts on different exchanges that together pay exactly $1 whatever
happens: "pays if A" on one venue plus "pays if not A" on the other. If both cost less
than $1 combined, after both taker fees, the difference is locked in at settlement.

Matched market families
  * BTC 15-minute Up/Down: identical contracts. Both exchanges settle on CF Benchmarks'
    BRTI, 60-second average before the window opens vs. before it closes, YES if close >=
    open. The bot also requires Kalshi's floor_strike == Polymarket's priceToBeat.
  * Game winners (NBA, NHL, MLB, WNBA, college basketball/football): matched by game date
    and team names. Leagues with ties (NFL) are off by default because tie and
    postponement rules can differ between the venues.

Execution (live): both legs are fill-or-kill limit orders, the thinner leg first. If the
second leg doesn't fill, one IOC retry at a slightly worse price is allowed only if the
pair still costs <= $1 + max_unwind_loss; otherwise the first leg is sold back (IOC).

Fees (verify; they change):
  Kalshi taker   0.07   x contracts x p x (1 - p), rounded up to the cent per order
  Polymarket US  0.0695 x contracts x p x (1 - p); 70% taker rebate through 2026-12-31

    python -m kalshi_bot arb                 # paper scan, crypto + sports
    python -m kalshi_bot arb --live          # needs Kalshi and Polymarket US API keys
    python -m kalshi_bot arb-report
"""
import base64
import math
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

PM_PUBLIC = "https://gateway.polymarket.us"
PM_TRADE = "https://api.polymarket.us"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
ET = ZoneInfo("America/New_York")

KALSHI_TAKER = 0.07
PM_TAKER = 0.0695
PM_REBATE = 0.70
PM_REBATE_UNTIL = datetime(2027, 1, 1, tzinfo=timezone.utc)   # "through December 31, 2026"

CRYPTO_SERIES = {"btc": "KXBTC15M", "eth": "KXETH15M", "sol": "KXSOL15M", "xrp": "KXXRP15M", "doge": "KXDOGE15M"}
LEAGUE_SERIES = {"nba": "KXNBAGAME", "nhl": "KXNHLGAME", "mlb": "KXMLBGAME", "wnba": "KXWNBAGAME",
                 "cbb": "KXNCAAMBGAME", "ncaab": "KXNCAAMBGAME", "cfb": "KXNCAAFGAME", "ncaaf": "KXNCAAFGAME",
                 "nfl": "KXNFLGAME"}
DEFAULT_LEAGUES = ("nba", "nhl", "mlb", "wnba", "cbb", "ncaab", "cfb", "ncaaf")


# ------------------------------------------------------------------ config
@dataclass
class ArbConfig:
    min_edge: float = 0.01          # profit per contract pair after fees, dollars
    min_profit: float = 0.10        # per trade, dollars
    max_contracts: int = 20         # per trade
    max_cost: float = 20.0          # dollars per trade (both legs)
    daily_cost_cap: float = 200.0   # dollars per day (both legs)
    max_unwind_loss: float = 0.02   # per contract pair, for the second-leg retry
    max_plausible_edge: float = 0.08  # real arbs between liquid venues are 1-3c; more means a wrong match
    pm_rebate: bool = True          # count Polymarket's taker rebate (through 2026-12-31)
    include_live_games: bool = False
    leagues: tuple = DEFAULT_LEAGUES
    crypto: bool = False            # 15-minute crypto Up/Down; off by default (sports/events are the focus)
    sports: bool = True             # game winners: US leagues, soccer, tennis, esports, cricket
    events: bool = True             # politics/culture/finance candidates; REVIEW ONLY, never auto-traded
    event_min_overlap: float = 0.7  # word overlap (Jaccard) needed to propose an event match
    crypto_min_secs_left: int = 90
    crypto_every: float = 2.0       # seconds between scans of one crypto pair
    sports_every: float = 20.0      # seconds between scans of one game
    live: bool = False


def kalshi_fee(n, p):
    return math.ceil(KALSHI_TAKER * n * p * (1 - p) * 100 - 1e-9) / 100


def pm_coef(cfg, now=None):
    now = now or datetime.now(timezone.utc)
    return PM_TAKER * (1 - PM_REBATE) if cfg.pm_rebate and now < PM_REBATE_UNTIL else PM_TAKER


def pm_fee(n, p, cfg, now=None):
    return math.ceil(pm_coef(cfg, now) * n * p * (1 - p) * 100 - 1e-9) / 100


# ------------------------------------------------------------------ books
@dataclass
class Level:
    price: float   # price of the contract being bought
    qty: float


def _f(x):
    if isinstance(x, dict):
        x = x.get("value")
    return float(x)


def kalshi_asks(orderbook):
    """Kalshi books list BIDS for YES and NO. Buying YES costs 1 - a NO bid (and vice versa).
    Returns {"yes": [Level...], "no": [Level...]} sorted cheapest first."""
    ob = orderbook.get("orderbook_fp") or orderbook.get("orderbook") or orderbook
    out = {}
    for side, other in (("yes", "no"), ("no", "yes")):
        lv = ob.get(f"{other}_dollars")
        if lv is not None:
            bids = [(float(p), float(q)) for p, q in lv]
        else:
            bids = [(float(p) / 100, float(q)) for p, q in (ob.get(other) or [])]
        out[side] = sorted((Level(round(1 - p, 4), q) for p, q in bids if q > 0), key=lambda l: l.price)
    return out


def pm_asks(book):
    """Polymarket US books are YES books: offers = YES asks; buying NO costs 1 - a YES bid."""
    md = book.get("marketData", book)
    yes = sorted((Level(round(_f(o["px"]), 4), float(o["qty"])) for o in md.get("offers", []) if float(o["qty"]) > 0),
                 key=lambda l: l.price)
    no = sorted((Level(round(1 - _f(b["px"]), 4), float(b["qty"])) for b in md.get("bids", []) if float(b["qty"]) > 0),
                key=lambda l: l.price)
    return {"yes": yes, "no": no, "state": md.get("state")}


# ------------------------------------------------------------------ pricing
@dataclass
class Instrument:
    venue: str      # "kalshi" | "pm"
    market: str     # Kalshi ticker or Polymarket slug
    side: str       # "yes" | "no"
    pays_on: str    # "A" | "B"


@dataclass
class Opportunity:
    pair: str
    leg_a: Instrument
    leg_b: Instrument
    n: int
    limit_a: float
    limit_b: float
    cost_a: float
    cost_b: float
    fee_a: float
    fee_b: float
    depth_a: float
    depth_b: float
    suspect: bool = False

    @property
    def total_cost(self):
        return self.cost_a + self.cost_b + self.fee_a + self.fee_b

    @property
    def profit(self):
        return self.n * 1.0 - self.total_cost

    @property
    def edge(self):
        return self.profit / self.n if self.n else 0.0


def walk(ladder_a, ladder_b, coef_a, coef_b, cfg):
    """Greedy two-ladder walk: add contract pairs while the marginal pair (prices plus
    approximate marginal fees) costs <= 1 - min_edge. Returns fills per ladder."""
    i = j = 0
    ra = ladder_a[0].qty if ladder_a else 0
    rb = ladder_b[0].qty if ladder_b else 0
    fills_a, fills_b, n, spend = [], [], 0, 0.0
    while i < len(ladder_a) and j < len(ladder_b) and n < cfg.max_contracts:
        pa, pb = ladder_a[i].price, ladder_b[j].price
        unit = pa + pb + coef_a * pa * (1 - pa) + coef_b * pb * (1 - pb)
        if unit > 1 - cfg.min_edge:
            break
        q = int(min(ra, rb, cfg.max_contracts - n, (cfg.max_cost - spend) // max(unit, 1e-9)))
        if q <= 0:
            if ra < 1:
                i += 1; ra = ladder_a[i].qty if i < len(ladder_a) else 0; continue
            if rb < 1:
                j += 1; rb = ladder_b[j].qty if j < len(ladder_b) else 0; continue
            break
        fills_a.append((pa, q)); fills_b.append((pb, q))
        n += q; spend += q * unit; ra -= q; rb -= q
        if ra < 1:
            i += 1; ra = ladder_a[i].qty if i < len(ladder_a) else 0
        if rb < 1:
            j += 1; rb = ladder_b[j].qty if j < len(ladder_b) else 0
    return n, fills_a, fills_b


def price_pair(pair_label, inst_a, ladder_a, inst_b, ladder_b, cfg, now=None):
    """Best arb buying inst_a (pays on A) and inst_b (pays on B) on different venues."""
    coef = lambda v: KALSHI_TAKER if v == "kalshi" else pm_coef(cfg, now)
    n, fa, fb = walk(ladder_a, ladder_b, coef(inst_a.venue), coef(inst_b.venue), cfg)
    if n <= 0:
        return None
    def fee(inst, fills):
        if inst.venue == "kalshi":
            return math.ceil(sum(KALSHI_TAKER * q * p * (1 - p) for p, q in fills) * 100 - 1e-9) / 100
        return math.ceil(sum(pm_coef(cfg, now) * q * p * (1 - p) for p, q in fills) * 100 - 1e-9) / 100
    opp = Opportunity(pair_label, inst_a, inst_b, n, max(p for p, _ in fa), max(p for p, _ in fb),
                      sum(p * q for p, q in fa), sum(p * q for p, q in fb), fee(inst_a, fa), fee(inst_b, fb),
                      sum(l.qty for l in ladder_a if l.price <= max(p for p, _ in fa)),
                      sum(l.qty for l in ladder_b if l.price <= max(p for p, _ in fb)))
    if opp.edge < cfg.min_edge or opp.profit < cfg.min_profit:
        return None
    if opp.edge > cfg.max_plausible_edge:
        opp.suspect = True
    return opp


# ------------------------------------------------------------------ clients
class PolyClient:
    """Polymarket US retail API. Public market data needs no key; trading needs an
    Ed25519 key from polymarket.us/developer (POLYMARKET_KEY_ID / POLYMARKET_SECRET_KEY)."""

    def __init__(self, key_id=None, secret=None, min_interval=0.08):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "hill-arb/0.1"
        self.key_id = key_id or os.environ.get("POLYMARKET_KEY_ID", "")
        secret = secret or os.environ.get("POLYMARKET_SECRET_KEY", "")
        self._key = None
        if self.key_id and secret:
            from cryptography.hazmat.primitives.asymmetric import ed25519
            self._key = ed25519.Ed25519PrivateKey.from_private_bytes(base64.b64decode(secret)[:32])
        self.min_interval, self._last = min_interval, 0.0

    @property
    def authed(self):
        return self._key is not None

    def _throttle(self):
        wait = self.min_interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def _headers(self, method, path):
        ts = str(int(time.time() * 1000))
        sig = base64.b64encode(self._key.sign(f"{ts}{method}{path}".encode())).decode()
        return {"X-PM-Access-Key": self.key_id, "X-PM-Timestamp": ts, "X-PM-Signature": sig,
                "Content-Type": "application/json"}

    def get(self, path, params=None, auth=False):
        base = PM_TRADE if auth else PM_PUBLIC
        for i in range(6):
            self._throttle()
            r = self.s.get(base + path, params=params, timeout=15,
                           headers=self._headers("GET", path) if auth else None)
            if r.status_code == 429:
                time.sleep(1.5 * (i + 1)); continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def events(self, **params):
        return self.get("/v1/events", params).get("events", [])

    def book(self, slug):
        return self.get(f"/v1/markets/{slug}/book")

    def balances(self):
        return self.get("/v1/account/balances", auth=True)

    def order(self, slug, outcome_side, action, qty, side_price, tif="TIME_IN_FORCE_FILL_OR_KILL"):
        """outcome_side yes/no, action buy/sell, side_price = price of THAT side.
        Polymarket prices are always YES prices, so a NO price q is sent as 1 - q."""
        intent = {("yes", "buy"): "ORDER_INTENT_BUY_LONG", ("yes", "sell"): "ORDER_INTENT_SELL_LONG",
                  ("no", "buy"): "ORDER_INTENT_BUY_SHORT", ("no", "sell"): "ORDER_INTENT_SELL_SHORT"}[(outcome_side, action)]
        yes_px = side_price if outcome_side == "yes" else 1 - side_price
        body = {"marketSlug": slug, "type": "ORDER_TYPE_LIMIT", "price": {"value": f"{yes_px:.4f}", "currency": "USD"},
                "quantity": qty, "tif": tif, "intent": intent,
                "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC", "synchronousExecution": True}
        path = "/v1/orders"
        h = self._headers("POST", path); h["Idempotency-Key"] = str(uuid.uuid4())
        self._throttle()
        r = self.s.post(PM_TRADE + path, json=body, headers=h, timeout=15)
        return r.status_code, (r.json() if r.content else {})

    @staticmethod
    def filled_qty(resp):
        """Best-effort fill count from a synchronous create response."""
        ex = resp.get("executions") or []
        got = sum(float(e.get("lastShares") or 0) for e in ex
                  if e.get("type") in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL"))
        if got:
            return got
        o = resp.get("order") or {}
        return float(o.get("cumQuantity") or 0)


_k_last = [0.0]


def kalshi_get(session, path, params=None, min_interval=0.15):
    """Throttled Kalshi public GET (about 6-7 requests/second) with backoff on 429."""
    for i in range(6):
        wait = min_interval - (time.time() - _k_last[0])
        if wait > 0:
            time.sleep(wait)
        _k_last[0] = time.time()
        r = session.get(KALSHI + path, params=params, timeout=15)
        if r.status_code == 429:
            time.sleep(1.0 * (i + 1)); continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def kalshi_book(session, ticker):
    return kalshi_asks(kalshi_get(session, f"/markets/{ticker}/orderbook"))


def kalshi_order(client, ticker, action, side, count, price, tif="fill_or_kill"):
    """Kalshi limit order at a dollar price; whole-cent prices use the integer field."""
    body = {"ticker": ticker, "action": action, "side": side, "count": int(count), "type": "limit",
            "client_order_id": str(uuid.uuid4()), "time_in_force": tif}
    c = round(price * 100, 6)
    if abs(c - round(c)) < 1e-6:
        body[f"{side}_price"] = int(round(c))
    else:
        body[f"{side}_price_dollars"] = f"{price:.4f}"
    resp = client._req("POST", "/portfolio/orders", json=body)
    o = resp.get("order", resp)
    filled = float(o.get("fill_count_fp") or o.get("fill_count") or 0)
    if not filled and o.get("status") == "executed":
        filled = count
    return filled, o


# ------------------------------------------------------------------ matching
@dataclass
class Pair:
    label: str
    kind: str
    instruments: list = field(default_factory=list)   # Instrument objects
    closes: datetime = None
    note: str = ""


def _ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def crypto_pairs(pm, ksess, now=None):
    now = now or datetime.now(timezone.utc)
    out = []
    evs = pm.events(active="true", closed="false", categories="crypto", limit=100)
    for e in evs:
        m = re.match(r"^([a-z]+)-updown-15m$", e.get("seriesSlug") or "")
        if not m or m.group(1) not in CRYPTO_SERIES:
            continue
        series = CRYPTO_SERIES[m.group(1)]
        for pmk in e.get("markets", []):
            t = pmk.get("assetPriceTerms") or {}
            if not t.get("windowStart") or not t.get("windowEnd"):
                continue
            ws, we = _ts(t["windowStart"]), _ts(t["windowEnd"])
            if not (ws <= now < we - timedelta(seconds=0)):
                continue
            ptb = (t.get("priceToBeat") or {}).get("value")
            r = kalshi_get(ksess, "/markets", {"series_ticker": series, "status": "open", "limit": 10})
            for km in r.get("markets", []):
                if _ts(km["open_time"]) == ws and _ts(km["close_time"]) == we:
                    ks = km.get("floor_strike")
                    if ptb is None or ks is None or abs(float(ptb) - float(ks)) > 0.005:
                        continue    # reference prices not both stamped, or they differ: not the same contract
                    out.append(Pair(f"{m.group(1).upper()} 15m {ws:%H:%M}Z", "crypto", [
                        Instrument("kalshi", km["ticker"], "yes", "A"), Instrument("kalshi", km["ticker"], "no", "B"),
                        Instrument("pm", pmk["slug"], "yes", "A"), Instrument("pm", pmk["slug"], "no", "B")],
                        we, f"strike {ptb} both venues"))
    return out


def _tokens(s):
    return set(re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split())


# words that appear in many clubs' names and say nothing about WHICH club it is
GENERIC = set("fc cf sc cd ac us bc sk ks fk rcd ud ca de la el club calcio sportivo sporting real atletico athletic "
              "city town united st state the university univ of and afc fsv sv vfl vfb tsv ssc as rc cs sd ef if "
              "kf nk hk bk gd cr ec se sa san santa sao saint".split())


def distinct(text):
    return {t for t in _tokens(text) if t not in GENERIC and len(t) > 1}


def team_score(label, team):
    lt = _tokens(label)
    name_t = distinct(team.get("name")) | distinct(team.get("safeName")) | distinct(team.get("alias"))
    score = len(distinct(label) & name_t)
    nick = (team.get("name") or "").split()[-1].lower() if team.get("name") else ""
    if score:                                       # "Los Angeles L": a lone letter only counts once the city matched
        for t in lt:
            if len(t) == 1 and nick.startswith(t):
                score += 1
    ab = (team.get("abbreviation") or "").lower()
    if len(ab) >= 3 and ab in lt:
        score += 2
    return score


def match_teams(kalshi_markets, pm_sides):
    """Map each Kalshi market (by yes_sub_title) to 'A' (PM long team) or 'B'. None if ambiguous."""
    teams = {("A" if s.get("long") else "B"): (s.get("team") or {"name": s.get("description")}) for s in pm_sides}
    if set(teams) != {"A", "B"}:
        return None
    out = {}
    for km in kalshi_markets:
        label = km.get("yes_sub_title") or km.get("title") or ""
        sa, sb = team_score(label, teams["A"]), team_score(label, teams["B"])
        if sa == sb or max(sa, sb) == 0:
            return None
        out[km["ticker"]] = "A" if sa > sb else "B"
    return out if sorted(out.values()) == ["A", "B"] else None


def sports_pairs(pm, ksess, cfg, now=None):
    now = now or datetime.now(timezone.utc)
    lo = now - timedelta(hours=4) if cfg.include_live_games else now
    evs = pm.events(active="true", closed="false", categories="sports", limit=200,
                    startTimeMin=lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    startTimeMax=(now + timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    kcache, out = {}, []
    for e in evs:
        league = (e.get("slug") or "").split("-")[0]
        if league not in cfg.leagues or league not in LEAGUE_SERIES:
            continue
        series = LEAGUE_SERIES[league]
        if series not in kcache:
            d = kalshi_get(ksess, "/events", {"series_ticker": series, "status": "open",
                                              "with_nested_markets": "true", "limit": 200})
            kcache[series] = d.get("events", [])
        for pmk in e.get("markets", []):
            if "winner" not in (pmk.get("sportsMarketType") or "") and "moneyline" not in (pmk.get("sportsMarketType") or ""):
                continue
            start = _ts(pmk.get("gameStartTime") or e.get("startTime"))
            if start <= now and not cfg.include_live_games:
                continue
            gdate = start.astimezone(ET).strftime("%y%b%d").upper()
            for kev in kcache[series]:
                if gdate not in kev["event_ticker"]:
                    continue
                kms = [m for m in kev.get("markets", []) if m.get("status") in ("active", "open")]
                if len(kms) != 2:
                    continue
                mp = match_teams(kms, pmk.get("marketSides", []))
                if not mp:
                    continue
                inst = [Instrument("pm", pmk["slug"], "yes", "A"), Instrument("pm", pmk["slug"], "no", "B")]
                for tk, who in mp.items():
                    other = "B" if who == "A" else "A"
                    inst += [Instrument("kalshi", tk, "yes", who), Instrument("kalshi", tk, "no", other)]
                out.append(Pair(e.get("title") or pmk["slug"], "sports", inst, start,
                                "game winner; check tie/postponement rules on both venues"))
                break
    return out


_SKIP = ("EXACT", "SET", "MAP", "SPREAD", "TOTAL", "H2H", "TABLETENNIS", "GAMES", "TEAMVS", "WINNER", "LONGGAME", "SHORTGAME")


def kalshi_game_series(ksess):
    """All Kalshi sports series that are plain game/match winners (ticker ends in GAME or MATCH)."""
    ser = kalshi_get(ksess, "/series", {"category": "Sports"}).get("series", [])
    out = []
    for x in ser:
        t = x["ticker"].upper()
        if t.startswith("KX") and (t.endswith("GAME") or t.endswith("MATCH")) and not any(k in t for k in _SKIP):
            out.append(x["ticker"])
    return out


_FAMILIES = {
    "tennis": ("ATP", "WTA", "ITF", "TENNIS", "CHALLENGER"),
    "esports": ("VALORANT", "CS2", "CSGO", "LOL", "DOTA", "EBASKETBALL", "ESPORT", "OVERWATCH", "COD", "R6"),
    "cricket": ("CRICKET", "IPL", "T20", "ODI", "BBL", "PSL"),
}


def sport_family(text):
    """Coarse sport for a Kalshi ticker or a Polymarket slug/tag text: tennis, esports, cricket or other."""
    t = re.sub(r"[^A-Z0-9]+", " ", (text or "").upper())
    words = set(t.split())
    for fam, keys in _FAMILIES.items():
        if any(k in words or (len(k) > 3 and k in t) for k in keys):
            return fam
    return "other"


def pm_family(pmk, e):
    parts = [pmk.get("slug") or "", e.get("slug") or "", e.get("seriesSlug") or ""]
    parts += [x.get("label") or "" for x in e.get("tags", []) if isinstance(x, dict)]
    fams = {sport_family(x) for x in parts} - {"other"}
    return fams.pop() if len(fams) == 1 else "other"


def _title_teams_in(text, team):
    return team_score(text, team) > 0


def generic_game_pairs(pm, ksess, cfg, now=None, series_cache={}):
    """Soccer (per-team Yes/No markets), tennis, esports, cricket and any other two-sided winner
    market, matched to Kalshi events by date and BOTH team names appearing in the event."""
    now = now or datetime.now(timezone.utc)
    lo = now - timedelta(hours=4) if cfg.include_live_games else now
    evs = pm.events(active="true", closed="false", categories="sports", limit=200,
                    startTimeMin=lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    startTimeMax=(now + timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    if "events" not in series_cache or time.time() - series_cache.get("t", 0) > 600:
        ev = {}
        for sr in kalshi_game_series(ksess):
            try:
                d = kalshi_get(ksess, "/events", {"series_ticker": sr, "status": "open", "with_nested_markets": "true", "limit": 200})
            except Exception:  # noqa: BLE001
                continue
            for e in d.get("events", []):
                ev[e["event_ticker"]] = e
        series_cache.update(events=ev, t=time.time())
    us = ("KXNBA", "KXNFL", "KXNHL", "KXMLB", "KXWNBA", "KXNCAAMB", "KXNCAAF", "KXNCAAWB", "KXNCAAMH", "KXNCAAWH")
    kevs = [k for k in series_cache["events"].values() if not k["event_ticker"].upper().startswith(us)]
    out, done = [], set()
    for e in evs:
        slug_league = (e.get("slug") or "").split("-")[0]
        if slug_league in cfg.leagues and slug_league in LEAGUE_SERIES:
            continue                       # US leagues handled by sports_pairs
        for pmk in e.get("markets", []):
            st = pmk.get("sportsMarketType") or ""
            if "winner" not in st:         # "to advance" includes extra time/penalties: a different contract
                continue
            start = _ts(pmk.get("gameStartTime") or e.get("startTime"))
            if start <= now and not cfg.include_live_games:
                continue
            days = {(start.astimezone(ET) + timedelta(days=d)).strftime("%y%b%d").upper() for d in (-1, 0, 1)}
            sides = pmk.get("marketSides", [])
            fam = pm_family(pmk, e)
            two_sided = len(sides) == 2 and all(x.get("team") for x in sides) and sides[0].get("description") not in ("Yes", "No")
            for kev in kevs:
                if not any(d in kev["event_ticker"] for d in days):
                    continue
                kfam = sport_family(kev["event_ticker"].split("-")[0])
                if kfam != fam:              # e.g. soccer "Barnet" vs a tennis player coded BAR
                    continue
                kms = [m for m in kev.get("markets", []) if m.get("status") in ("active", "open")]
                inst = None
                if two_sided:                        # tennis, esports, cricket, hockey: A/B teams
                    ta, tb = sides[0]["team"], sides[1]["team"]
                    if not (_title_teams_in(kev.get("title", ""), ta) and _title_teams_in(kev.get("title", ""), tb)):
                        continue
                    mp = match_teams([m for m in kms if "tie" not in (m.get("yes_sub_title") or "").lower()], sides)
                    if not mp:
                        continue
                    inst = [Instrument("pm", pmk["slug"], "yes", "A"), Instrument("pm", pmk["slug"], "no", "B")]
                    for tk, who in mp.items():
                        other = "B" if who == "A" else "A"
                        inst += [Instrument("kalshi", tk, "yes", who), Instrument("kalshi", tk, "no", other)]
                else:                                # soccer: one Yes/No market per outcome ("Will X win")
                    q = pmk.get("question") or ""
                    team = (sides[0].get("team") if sides else None) or {}
                    if not team or not _title_teams_in(kev.get("title", ""), team):
                        continue
                    cands = [m for m in kms if team_score(m.get("yes_sub_title") or "", team) > 0
                             and "tie" not in (m.get("yes_sub_title") or "").lower()]
                    if len(cands) != 1:
                        continue
                    inst = [Instrument("pm", pmk["slug"], "yes", "A"), Instrument("pm", pmk["slug"], "no", "B"),
                            Instrument("kalshi", cands[0]["ticker"], "yes", "A"), Instrument("kalshi", cands[0]["ticker"], "no", "B")]
                key = (pmk["slug"], inst[2].market)
                if key in done:
                    continue
                done.add(key)
                out.append(Pair(f"{e.get('title') or pmk['slug']} [{(sides[0].get('description') if sides else '')}]", "sports", inst, start,
                                "check settlement rules: regulation time vs extra time, retirement, postponement"))
                break
    return out


# ------------------------------------------------------------------ event candidates (review only)
_STOP = set("will the a an of to in on by be at is are for and or as from with than this that who what when win wins".split())


def _norm_tokens(text):
    return {t for t in re.sub(r"[^a-z0-9 ]", " ", (text or "").lower()).split() if t not in _STOP and len(t) > 1}


def title_overlap(a, b):
    """Jaccard overlap of the meaningful words; needs the same numbers and proper nouns on both sides."""
    ta, tb = _norm_tokens(a), _norm_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def event_candidates(pm, ksess, cfg, log=print):
    """Politics/culture/finance/science: PM markets whose question closely matches a Kalshi market
    title. Returned as REVIEW candidates only; wording differences make auto-trading unsafe."""
    pmm = []
    for cat in ("politics", "culture", "finance", "science"):
        try:
            for e in pm.events(active="true", closed="false", categories=cat, limit=100):
                for m in e.get("markets", []):
                    if len(m.get("marketSides", [])) == 2:
                        pmm.append((m["slug"], m.get("question") or e.get("title") or "", m.get("endDate")))
        except Exception as ex:  # noqa: BLE001
            log(f"[events] {cat}: {type(ex).__name__}")
    km, cur = [], None
    for _ in range(8):
        d = kalshi_get(ksess, "/events", {"status": "open", "with_nested_markets": "true", "limit": 200, **({"cursor": cur} if cur else {})})
        for e in d.get("events", []):
            if e.get("category") in ("Sports",):
                continue
            for m in e.get("markets", []):
                if m.get("status") in ("active", "open"):
                    km.append((m["ticker"], " ".join(filter(None, [e.get("title"), m.get("yes_sub_title")])), m.get("close_time")))
        cur = d.get("cursor")
        if not cur:
            break
    out = []
    for slug, q, end in pmm:
        def close_enough(kc):
            try:
                return abs((_ts(end) - _ts(kc)).total_seconds()) < 3 * 86400
            except Exception:  # noqa: BLE001
                return False
        best = max(((title_overlap(q, kt), tk, kt, kc) for tk, kt, kc in km if close_enough(kc)), default=(0, None, None, None))
        if best[0] >= cfg.event_min_overlap:
            out.append((best[0], slug, q, best[1], best[2]))
    log(f"[events] {len(pmm)} Polymarket event markets, {len(km)} Kalshi markets, {len(out)} text matches")
    return sorted(out, reverse=True)


def price_event_candidate(pm, ksess, slug, ticker, cfg):
    pb = pm_asks(pm.book(slug)); kb = kalshi_book(ksess, ticker)
    best = None
    for (va, la), (vb, lb) in ((("pm yes", pb["yes"]), ("kalshi no", kb["no"])), (("kalshi yes", kb["yes"]), ("pm no", pb["no"]))):
        if la and lb:
            c = la[0].price + lb[0].price
            f = PM_TAKER * (1 - PM_REBATE) * la[0].price * (1 - la[0].price) * (1 if va.startswith("pm") else 0) \
                + KALSHI_TAKER * lb[0].price * (1 - lb[0].price) * (1 if vb.startswith("kalshi") else 0) \
                + (PM_TAKER * (1 - PM_REBATE) * lb[0].price * (1 - lb[0].price) if vb.startswith("pm") else 0) \
                + (KALSHI_TAKER * la[0].price * (1 - la[0].price) if va.startswith("kalshi") else 0)
            if best is None or c + f < best[0]:
                best = (c + f, f"{va} {la[0].price:.2f} ({la[0].qty:.0f}) + {vb} {lb[0].price:.2f} ({lb[0].qty:.0f})")
    return best


# ------------------------------------------------------------------ engine
SCHEMA = """
CREATE TABLE IF NOT EXISTS opps (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, pair TEXT, kind TEXT,
  a_venue TEXT, a_market TEXT, a_side TEXT, a_limit REAL,
  b_venue TEXT, b_market TEXT, b_side TEXT, b_limit REAL,
  n INTEGER, total_cost REAL, profit REAL, edge REAL, depth_a REAL, depth_b REAL,
  persisted_1s INTEGER, status TEXT, detail TEXT);
"""


class ArbBot:
    def __init__(self, cfg: ArbConfig, db="data/arb.sqlite", kalshi=None, pm=None):
        os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
        self.cfg, self.db = cfg, sqlite3.connect(db)
        self.db.executescript(SCHEMA)
        self.pm = pm or PolyClient()
        self.ks = requests.Session()
        self.kalshi = kalshi
        self.mode = "live" if cfg.live else "paper"
        self._seen, self._last_scan = {}, {}

    def books(self, pair):
        b = {}
        for inst in pair.instruments:
            key = (inst.venue, inst.market)
            if key in b:
                continue
            b[key] = kalshi_book(self.ks, inst.market) if inst.venue == "kalshi" else pm_asks(self.pm.book(inst.market))
        return b

    def best(self, pair, books, now=None):
        best = None
        for ia in (i for i in pair.instruments if i.pays_on == "A"):
            for ib in (i for i in pair.instruments if i.pays_on == "B" and i.venue != ia.venue):
                opp = price_pair(pair.label, ia, books[(ia.venue, ia.market)][ia.side],
                                 ib, books[(ib.venue, ib.market)][ib.side], self.cfg, now)
                if opp and (best is None or opp.profit > best.profit):
                    best = opp
        return best

    def spent_today(self):
        start = datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        return self.db.execute("SELECT COALESCE(SUM(total_cost),0) FROM opps WHERE mode=? AND ts>=? AND status IN ('filled','paper')",
                               (self.mode, start)).fetchone()[0]

    def record(self, pair, opp, persisted, status, detail=""):
        self.db.execute("INSERT INTO opps (ts,mode,pair,kind,a_venue,a_market,a_side,a_limit,b_venue,b_market,b_side,b_limit,"
                        "n,total_cost,profit,edge,depth_a,depth_b,persisted_1s,status,detail) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), self.mode, pair.label, pair.kind, opp.leg_a.venue, opp.leg_a.market, opp.leg_a.side,
                         opp.limit_a, opp.leg_b.venue, opp.leg_b.market, opp.leg_b.side, opp.limit_b, opp.n,
                         opp.total_cost, opp.profit, opp.edge, opp.depth_a, opp.depth_b, persisted, status, detail))
        self.db.commit()

    def _place(self, inst, n, price, action="buy", tif=None):
        if inst.venue == "kalshi":
            got, _ = kalshi_order(self.kalshi, inst.market, action, inst.side, n, price,
                                  tif or "fill_or_kill")
            return got
        code, resp = self.pm.order(inst.market, inst.side, action, n, price,
                                   tif or "TIME_IN_FORCE_FILL_OR_KILL")
        return self.pm.filled_qty(resp) if code == 200 else 0.0

    def funds_ok(self, opp):
        need = {"kalshi": 0.0, "pm": 0.0}
        need[opp.leg_a.venue] += opp.cost_a + opp.fee_a
        need[opp.leg_b.venue] += opp.cost_b + opp.fee_b
        k = self.kalshi.balance_cents() / 100
        b = self.pm.balances().get("balances") or [{}]
        p = float(b[0].get("buyingPower") or 0)
        return k >= need["kalshi"] and p >= need["pm"], f"kalshi ${k:.2f} (need {need['kalshi']:.2f}), polymarket ${p:.2f} (need {need['pm']:.2f})"

    def execute(self, pair, opp):
        ok, why = self.funds_ok(opp)
        if not ok:
            return "no_funds", why
        # thinner leg first: it is the one most likely to vanish
        legs = sorted([(opp.leg_a, opp.limit_a, opp.depth_a), (opp.leg_b, opp.limit_b, opp.depth_b)], key=lambda x: x[2])
        (l1, p1, _), (l2, p2, _) = legs
        f1 = self._place(l1, opp.n, p1)
        if f1 < opp.n:
            return "leg1_not_filled", f"{l1.venue} filled {f1}/{opp.n}"
        f2 = self._place(l2, opp.n, p2)
        if f2 >= opp.n:
            return "filled", ""
        retry = round(p2 + self.cfg.max_unwind_loss + 0.01, 2)
        if p1 + retry <= 1 + self.cfg.max_unwind_loss:
            f2 += self._place(l2, opp.n - f2, retry, tif="immediate_or_cancel" if l2.venue == "kalshi"
                              else "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")
            if f2 >= opp.n:
                return "filled", f"leg2 retried at {retry}"
        rest = opp.n - f2
        unwind_px = max(0.01, round(p1 - 0.05, 2))
        self._place(l1, rest, unwind_px, action="sell",
                    tif="immediate_or_cancel" if l1.venue == "kalshi" else "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL")
        return "unwound", f"leg2 filled {f2}/{opp.n}; sold back {rest} of leg1 at >= {unwind_px}"

    def scan_once(self, pairs, log=print):
        found = 0
        for pair in pairs:
            every = self.cfg.crypto_every if pair.kind == "crypto" else self.cfg.sports_every
            if time.time() - self._last_scan.get(pair.label, 0) < every:
                continue
            self._last_scan[pair.label] = time.time()
            now = datetime.now(timezone.utc)
            if pair.kind == "crypto" and (pair.closes - now).total_seconds() < self.cfg.crypto_min_secs_left:
                continue
            try:
                books = self.books(pair)
            except Exception as e:  # noqa: BLE001
                log(f"[books] {pair.label}: {type(e).__name__} {str(e)[:100]}")
                continue
            opp = self.best(pair, books, now)
            if not opp:
                continue
            key = (pair.label, opp.leg_a.market, opp.leg_a.side, opp.leg_b.market, opp.leg_b.side)
            if opp.suspect:       # edge too big to be real: almost certainly two different contracts
                if time.time() - self._seen.get(("suspect",) + key, 0) > 600:
                    self._seen[("suspect",) + key] = time.time()
                    log(f"[suspect] {pair.label}: {opp.edge * 100:.0f}c/pair is not plausible; likely a mismatched pair "
                        f"({opp.leg_a.venue} {opp.leg_a.market} / {opp.leg_b.venue} {opp.leg_b.market}); skipped")
                continue
            found += 1
            if time.time() - self._seen.get(key, 0) < 30:
                continue          # same opportunity: record once per 30 s
            self._seen[key] = time.time()
            time.sleep(1.0)
            try:
                again = self.best(pair, self.books(pair))
            except Exception:  # noqa: BLE001
                again = None
            persisted = int(again is not None)
            msg = (f"[{self.mode}] {pair.label}: buy {opp.leg_a.venue} {opp.leg_a.side.upper()} @{opp.limit_a:.3f} + "
                   f"{opp.leg_b.venue} {opp.leg_b.side.upper()} @{opp.limit_b:.3f} x{opp.n} -> cost ${opp.total_cost:.2f}, "
                   f"locked profit ${opp.profit:.2f} ({opp.edge * 100:.1f}c/pair), still there 1s later: {bool(persisted)}")
            if not self.cfg.live:
                self.record(pair, opp, persisted, "paper"); log(msg); continue
            if not again:
                self.record(pair, opp, 0, "gone"); log(msg + " -> skipped, gone"); continue
            if self.spent_today() + again.total_cost > self.cfg.daily_cost_cap:
                self.record(pair, again, 1, "cap"); log(msg + " -> daily cap"); continue
            status, detail = self.execute(pair, again)
            self.record(pair, again, 1, status, detail)
            log(msg + f" -> {status} {detail}")
        return found

    def run(self, minutes=None, log=print):
        end = time.time() + minutes * 60 if minutes else float("inf")
        pairs, refreshed = [], 0
        log(f"[start] mode={self.mode} sports={self.cfg.sports} events(review)={self.cfg.events} crypto={self.cfg.crypto} min_edge={self.cfg.min_edge}")
        last_events = 0
        while time.time() < end:
            if time.time() - refreshed > 60:
                pairs = []
                try:
                    if self.cfg.crypto:
                        pairs += crypto_pairs(self.pm, self.ks)
                    if self.cfg.sports:
                        pairs += sports_pairs(self.pm, self.ks, self.cfg)
                        pairs += generic_game_pairs(self.pm, self.ks, self.cfg)
                except Exception as e:  # noqa: BLE001
                    log(f"[match] {type(e).__name__}: {str(e)[:150]}")
                refreshed = time.time()
                log(f"[match] {len(pairs)} matched markets: " + ", ".join(p.label for p in pairs[:12]))
            if self.cfg.events and time.time() - last_events > 900:
                last_events = time.time()
                try:
                    for ov, slug, q, tk, kt in event_candidates(self.pm, self.ks, self.cfg, log)[:40]:
                        pr = price_event_candidate(self.pm, self.ks, slug, tk, self.cfg)
                        if pr and 0.90 <= pr[0] < 1.0:
                            log(f"[REVIEW] cost {pr[0]:.3f} after fees ({pr[1]}) | PM: {q[:70]} ({slug}) | Kalshi: {kt[:70]} ({tk}) | match {ov:.2f}")
                except Exception as e:  # noqa: BLE001
                    log(f"[events] {type(e).__name__}: {str(e)[:150]}")
            self.scan_once(pairs, log)
            time.sleep(0.2)


def report(db="data/arb.sqlite"):
    con = sqlite3.connect(db)
    for mode in ("paper", "live"):
        rows = con.execute("SELECT kind, COUNT(*), SUM(profit), AVG(edge), SUM(persisted_1s), SUM(total_cost) FROM opps "
                           "WHERE mode=? GROUP BY kind", (mode,)).fetchall()
        for kind, n, prof, edge, pers, cost in rows:
            print(f"{mode:5} {kind:7} {n:>4} opportunities | locked profit ${prof or 0:.2f} on ${cost or 0:.2f} | "
                  f"avg edge {100 * (edge or 0):.1f}c/pair | still there after 1s: {pers or 0}/{n}")
        for st, n in con.execute("SELECT status, COUNT(*) FROM opps WHERE mode=? GROUP BY status", (mode,)):
            print(f"      status {st}: {n}")
