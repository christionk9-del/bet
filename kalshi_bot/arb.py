"""Kalshi <-> Polymarket US arbitrage bot (paper by default).

An arb is two contracts on different exchanges that together pay exactly $1 whatever
happens: "pays if A" on one venue plus "pays if not A" on the other. If both cost less
than $1 combined, after both taker fees, the difference is locked in at settlement.

Matched market families
  * Game winners: matched by kalshi_bot/matcher.py. A pair needs the same sport, the same
    league (explicit map; unknown never matches) and the same event date. Team names alone
    never match a different sport or a different date. Start times must sit within a
    tolerance, both teams must match on full names or curated aliases, and settlement
    terms must agree. An NFL moneyline tie is flagged as unhedged and stays "review".
    Pairs the matcher cannot fully verify are paper only, never traded.
  * BTC/ETH/SOL/XRP 15-minute Up/Down (off by default): identical contracts; the bot also
    requires Kalshi's floor_strike == Polymarket's priceToBeat.

Safety (live): PAPER is the default. Live needs BOTH --live and ARB_ENABLE_LIVE=yes.
Per-trade, open-exposure and daily caps, a daily loss limit, and a kill switch (a file,
data/KILL by default, or ARB_KILL=1) all apply. Both legs are fill-or-kill limit orders,
the thinner leg first. If the second leg is not filled within leg_timeout_s, the first
leg is sold back and the sale is verified from the venue's fill count; an unverified
unwind trips the kill switch.

Fees (configurable in ArbConfig / ARB_* env vars; verify, they change):
  Kalshi taker   0.07   x contracts x p x (1 - p), rounded up to the cent per order
  Polymarket US  0.0695 x contracts x p x (1 - p); 70% taker rebate through 2026-12-31

    python -m kalshi_bot arb                 # paper scan
    python -m kalshi_bot paper-run           # paper scan that logs every candidate and why
    python -m kalshi_bot paper-report        # verified locks, rejects by reason, estimated P&L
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

from . import matcher

PM_PUBLIC = "https://gateway.polymarket.us"
PM_TRADE = "https://api.polymarket.us"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
ET = ZoneInfo("America/New_York")

KALSHI_TAKER = 0.07
PM_TAKER = 0.0695
PM_REBATE = 0.70
PM_REBATE_UNTIL = datetime(2027, 1, 1, tzinfo=timezone.utc)   # "through December 31, 2026"

CRYPTO_SERIES = {"btc": "KXBTC15M", "eth": "KXETH15M", "sol": "KXSOL15M", "xrp": "KXXRP15M", "doge": "KXDOGE15M"}
DEFAULT_LEAGUES = ("nfl", "ncaaf", "nba", "ncaamb")    # NFL, college football, NBA, men's college basketball
LIVE_ENV = "ARB_ENABLE_LIVE"      # live trading needs --live AND this env var set to yes
KILL_ENV = "ARB_KILL"


# ------------------------------------------------------------------ config
@dataclass
class ArbConfig:
    min_edge: float = 0.01          # profit per contract pair after fees and slippage, dollars
    min_profit: float = 0.10        # per trade, dollars
    slippage: float = 0.005         # allowance per contract pair, dollars, on top of fees
    max_contracts: int = 20         # per trade
    max_cost: float = 20.0          # max stake per arb, dollars (both legs)
    daily_cost_cap: float = 200.0   # dollars per day (both legs)
    max_open_exposure: float = 100.0  # dollars in filled trades whose games have not settled
    daily_loss_limit: float = 10.0  # realized loss (unwinds) per day that stops live trading
    max_unwind_loss: float = 0.02   # per contract pair, for the second-leg retry
    leg_timeout_s: float = 5.0      # seconds to get the second leg before unwinding the first
    unwind_attempts: int = 4        # sell-back tries, each at a lower price
    unwind_step: float = 0.03       # dollars lower per sell-back try
    max_plausible_edge: float = 0.08  # real arbs between liquid venues are 1-3c; more means a wrong match
    start_tolerance_hours: float = 3.0  # both venues' start times must be this close
    kalshi_taker: float = KALSHI_TAKER
    pm_taker: float = PM_TAKER
    pm_rebate_frac: float = PM_REBATE
    pm_rebate_until: datetime = PM_REBATE_UNTIL
    pm_rebate: bool = True          # count Polymarket's taker rebate until pm_rebate_until
    include_live_games: bool = False
    leagues: tuple = DEFAULT_LEAGUES  # league ids from matcher.LEAGUES to scan; empty = every mapped league
    crypto: bool = False            # 15-minute crypto Up/Down; off by default
    sports: bool = True             # game winners in the leagues listed in `leagues`
    mens_only: bool = True          # never scan or match a women's league or a women's game
    events: bool = True             # politics/culture/finance candidates; REVIEW ONLY, never auto-traded
    event_min_overlap: float = 0.7  # word overlap (Jaccard) needed to propose an event match
    crypto_min_secs_left: int = 90
    crypto_every: float = 2.0       # seconds between scans of one crypto pair
    sports_every: float = 20.0      # seconds between scans of one game
    kill_file: str = "data/KILL"    # if this file exists, no orders are sent and the bot stops
    live: bool = False

    @classmethod
    def from_env(cls, **over):
        """Defaults, then ARB_<FIELD> environment variables (numbers only), then keyword overrides."""
        cfg = cls()
        for name, default in list(vars(cfg).items()):
            raw = os.environ.get("ARB_" + name.upper())
            if raw is not None and isinstance(default, (int, float)) and not isinstance(default, bool):
                setattr(cfg, name, type(default)(float(raw)))
        if os.environ.get("ARB_LEAGUES") is not None:
            cfg.leagues = tuple(x.strip().lower() for x in os.environ["ARB_LEAGUES"].split(",") if x.strip())
        if os.environ.get("ARB_KILL_FILE"):
            cfg.kill_file = os.environ["ARB_KILL_FILE"]
        for k, v in over.items():
            if v is not None:
                setattr(cfg, k, v)
        if cfg.mens_only:
            cfg.leagues = tuple(lg for lg in cfg.leagues if lg not in matcher.WOMENS_LEAGUES)
        return cfg


def live_enabled():
    return os.environ.get(LIVE_ENV, "").strip().lower() in ("1", "yes", "true")


def kalshi_fee(n, p, cfg=None):
    rate = cfg.kalshi_taker if cfg else KALSHI_TAKER
    return math.ceil(rate * n * p * (1 - p) * 100 - 1e-9) / 100


def pm_coef(cfg, now=None):
    now = now or datetime.now(timezone.utc)
    return cfg.pm_taker * (1 - cfg.pm_rebate_frac) if cfg.pm_rebate and now < cfg.pm_rebate_until else cfg.pm_taker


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
    slip: float = 0.0       # slippage allowance for the whole trade, dollars

    @property
    def total_cost(self):
        """Prices plus both venues' fees: the cash the trade needs."""
        return self.cost_a + self.cost_b + self.fee_a + self.fee_b

    @property
    def net_cost_per_pair(self):
        """Prices + fees + slippage allowance per paired contract. An arb needs this below $1.00."""
        return (self.total_cost + self.slip) / self.n if self.n else float("inf")

    @property
    def profit(self):
        return self.n * 1.0 - self.total_cost - self.slip

    @property
    def edge(self):
        return self.profit / self.n if self.n else 0.0


def walk(ladder_a, ladder_b, coef_a, coef_b, cfg):
    """Greedy two-ladder walk: add contract pairs while the marginal pair (prices, marginal
    fees and the slippage allowance) costs <= 1 - min_edge. Both legs always get the SAME
    number of contracts, never more than either book shows. Returns fills per ladder."""
    i = j = 0
    ra = ladder_a[0].qty if ladder_a else 0
    rb = ladder_b[0].qty if ladder_b else 0
    fills_a, fills_b, n, spend = [], [], 0, 0.0
    while i < len(ladder_a) and j < len(ladder_b) and n < cfg.max_contracts:
        pa, pb = ladder_a[i].price, ladder_b[j].price
        unit = pa + pb + coef_a * pa * (1 - pa) + coef_b * pb * (1 - pb) + cfg.slippage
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
    coef = lambda v: cfg.kalshi_taker if v == "kalshi" else pm_coef(cfg, now)
    n, fa, fb = walk(ladder_a, ladder_b, coef(inst_a.venue), coef(inst_b.venue), cfg)
    if n <= 0:
        return None
    def fee(inst, fills):
        if inst.venue == "kalshi":
            return math.ceil(sum(cfg.kalshi_taker * q * p * (1 - p) for p, q in fills) * 100 - 1e-9) / 100
        return math.ceil(sum(pm_coef(cfg, now) * q * p * (1 - p) for p, q in fills) * 100 - 1e-9) / 100
    opp = Opportunity(pair_label, inst_a, inst_b, n, max(p for p, _ in fa), max(p for p, _ in fb),
                      sum(p * q for p, q in fa), sum(p * q for p, q in fb), fee(inst_a, fa), fee(inst_b, fb),
                      sum(l.qty for l in ladder_a if l.price <= max(p for p, _ in fa)),
                      sum(l.qty for l in ladder_b if l.price <= max(p for p, _ in fb)),
                      slip=n * cfg.slippage)
    if opp.net_cost_per_pair >= 1.0:
        return None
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
        self.s.headers["User-Agent"] = "kalshi-pm-arb/0.2"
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
    status: str = "verified"        # "verified" may trade live; "review" is paper only
    checks: list = field(default_factory=list)   # (name, ok, detail) from the matcher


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


def _series_tags(ksess, series, cache={}):
    if series not in cache:
        try:
            cache[series] = (kalshi_get(ksess, f"/series/{series}").get("series") or {}).get("tags") or []
        except Exception:  # noqa: BLE001
            cache[series] = []
    return cache[series]


def _kalshi_games(ksess, league, cache):
    """Open Kalshi games for one mapped league, normalized. Cached for 10 minutes."""
    hit = cache.get(league)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    games = []
    for series in matcher.LEAGUES[league][2]:
        d = kalshi_get(ksess, "/events", {"series_ticker": series, "status": "open", "with_nested_markets": "true", "limit": 200})
        for e in d.get("events", []):
            e.setdefault("series_ticker", series)
            g = matcher.kalshi_game(e, _series_tags(ksess, series))
            if g:
                games.append(g)
    cache[league] = (time.time(), games)
    return games


def pm_sports_events(pm, cfg, now):
    lo = now - timedelta(hours=4) if cfg.include_live_games else now
    out, seen = [], set()
    for page in range(5):
        evs = pm.events(active="true", closed="false", categories="sports", limit=200, offset=page * 200,
                        startTimeMin=lo.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        startTimeMax=(now + timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        fresh = [e for e in evs if e.get("slug") not in seen]
        seen.update(e.get("slug") for e in fresh)
        out += fresh
        if len(evs) < 200 or not fresh:
            break
    return out


def game_pairs(pm, ksess, cfg, now=None, cache={}):
    """Match Polymarket US games to Kalshi games with the strict matcher.
    Returns (pairs, audit). audit has one MatchResult per Polymarket game, including rejects."""
    now = now or datetime.now(timezone.utc)
    pairs, audit = [], []
    for e in pm_sports_events(pm, cfg, now):
        pg = matcher.pm_game(e)
        if pg is None:
            continue
        if pg.start <= now and not cfg.include_live_games:
            continue
        if cfg.leagues and pg.league not in cfg.leagues:
            continue                       # not a league we scan (unknown leagues are never matched)
        if cfg.mens_only and pg.league in matcher.WOMENS_LEAGUES:
            continue
        if pg.league is None:
            audit.append(matcher.MatchResult("rejected", [matcher.Check(
                "sport", False, f"unknown sport/league for polymarket '{(e.get('slug') or '').split('-')[0]}'; unknown never matches")],
                pm_id=pg.id))
            continue
        try:
            kgs = _kalshi_games(ksess, pg.league, cache)
        except Exception as ex:  # noqa: BLE001
            audit.append(matcher.MatchResult("rejected", [matcher.Check("kalshi", False, f"{type(ex).__name__} loading league")], pm_id=pg.id))
            continue
        results = [matcher.match_game(kg, pg, cfg.start_tolerance_hours, cfg.mens_only) for kg in kgs]
        good = [r for r in results if r.status != "rejected"]
        if len(good) > 1:
            audit.append(matcher.MatchResult("rejected", [matcher.Check(
                "unique", False, "more than one Kalshi game matches: " + ", ".join(r.kalshi_id for r in good))], pm_id=pg.id))
            continue
        if not good:
            best = max(results, key=lambda r: len(r.checks), default=None)
            audit.append(best if best and len(best.checks) > 2 else matcher.MatchResult(
                "rejected", [matcher.Check("counterpart", False, f"no Kalshi game for these teams in {pg.league}")], pm_id=pg.id))
            continue
        r = good[0]
        audit.append(r)
        for mt in r.pairs:
            pairs.append(Pair(mt.label, "sports", [Instrument(l.venue, l.market, l.side, l.pays_on) for l in mt.legs],
                              pg.start, r.checks[-2].detail if len(r.checks) > 1 else "", r.status,
                              [(c.name, c.ok, c.detail) for c in r.checks]))
    return pairs, audit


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
    """Cheapest way to hold both sides, per pair, after fees. Review only: never traded."""
    pb = pm_asks(pm.book(slug)); kb = kalshi_book(ksess, ticker)
    fee = {"pm": pm_coef(cfg), "kalshi": cfg.kalshi_taker}
    best = None
    for (va, la), (vb, lb) in ((("pm", pb["yes"]), ("kalshi", kb["no"])), (("kalshi", kb["yes"]), ("pm", pb["no"]))):
        if la and lb:
            pa, pb_ = la[0].price, lb[0].price
            total = pa + pb_ + fee[va] * pa * (1 - pa) + fee[vb] * pb_ * (1 - pb_)
            if best is None or total < best[0]:
                best = (total, f"{va} yes {pa:.2f} ({la[0].qty:.0f}) + {vb} no {pb_:.2f} ({lb[0].qty:.0f})")
    return best


# ------------------------------------------------------------------ engine
SCHEMA = """
CREATE TABLE IF NOT EXISTS opps (
  id INTEGER PRIMARY KEY, ts REAL, mode TEXT, pair TEXT, kind TEXT,
  a_venue TEXT, a_market TEXT, a_side TEXT, a_limit REAL,
  b_venue TEXT, b_market TEXT, b_side TEXT, b_limit REAL,
  n INTEGER, total_cost REAL, profit REAL, edge REAL, depth_a REAL, depth_b REAL,
  persisted_1s INTEGER, status TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY, ts REAL, run TEXT, pm_id TEXT, kalshi_id TEXT, status TEXT, reason TEXT, checks TEXT);
"""
_NEW_COLUMNS = ("match_status TEXT", "realized REAL", "closes REAL")
_IOC = {"kalshi": "immediate_or_cancel", "pm": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL"}


def open_db(db):
    os.makedirs(os.path.dirname(db) or ".", exist_ok=True)
    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    for col in _NEW_COLUMNS:
        try:
            con.execute(f"ALTER TABLE opps ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass                                   # already there
    return con


class ArbBot:
    def __init__(self, cfg: ArbConfig, db="data/arb.sqlite", kalshi=None, pm=None, audit=False):
        if cfg.live and not live_enabled():
            raise RuntimeError(f"Live trading needs both --live and {LIVE_ENV}=yes in the environment. Staying out.")
        self.cfg, self.db = cfg, open_db(db)
        self.pm = pm or PolyClient()
        self.ks = requests.Session()
        self.kalshi = kalshi
        self.mode = "live" if cfg.live else "paper"
        self.audit = audit
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._seen, self._last_scan, self._audited = {}, {}, set()

    # ---- safety state
    def killed(self):
        return os.path.exists(self.cfg.kill_file) or os.environ.get(KILL_ENV, "").strip().lower() in ("1", "yes", "true")

    def trip_kill(self, reason, log=print):
        os.makedirs(os.path.dirname(self.cfg.kill_file) or ".", exist_ok=True)
        with open(self.cfg.kill_file, "w") as fh:
            fh.write(f"{datetime.now(timezone.utc).isoformat()} {reason}\n")
        log(f"[KILL] {reason}. No more orders until {self.cfg.kill_file} is deleted.")

    def _day_start(self):
        return datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def spent_today(self):
        return self.db.execute("SELECT COALESCE(SUM(total_cost),0) FROM opps WHERE mode=? AND ts>=? AND status IN ('filled','paper')",
                               (self.mode, self._day_start())).fetchone()[0]

    def open_exposure(self):
        """Dollars in filled (or stuck) trades whose game has not finished yet."""
        return self.db.execute("SELECT COALESCE(SUM(total_cost),0) FROM opps WHERE mode=? AND status IN ('filled','unwind_failed') "
                               "AND (closes IS NULL OR closes > ?)", (self.mode, time.time() - 6 * 3600)).fetchone()[0]

    def loss_today(self):
        """Realized loss today from unwinds, as a positive number."""
        return -self.db.execute("SELECT COALESCE(SUM(realized),0) FROM opps WHERE mode=? AND ts>=? AND realized < 0",
                                (self.mode, self._day_start())).fetchone()[0]

    # ---- books and pricing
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

    def record(self, pair, opp, persisted, status, detail="", realized=None):
        self.db.execute("INSERT INTO opps (ts,mode,pair,kind,a_venue,a_market,a_side,a_limit,b_venue,b_market,b_side,b_limit,"
                        "n,total_cost,profit,edge,depth_a,depth_b,persisted_1s,status,detail,match_status,realized,closes) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), self.mode, pair.label, pair.kind, opp.leg_a.venue, opp.leg_a.market, opp.leg_a.side,
                         opp.limit_a, opp.leg_b.venue, opp.leg_b.market, opp.leg_b.side, opp.limit_b, opp.n,
                         opp.total_cost, opp.profit, opp.edge, opp.depth_a, opp.depth_b, persisted, status, detail,
                         pair.status, realized, pair.closes.timestamp() if pair.closes else None))
        self.db.commit()

    def log_audit(self, audit, log=print):
        """Store every candidate with the reason it passed or failed (once per run per outcome)."""
        import json
        for r in audit:
            key = (r.pm_id, r.kalshi_id, r.status, r.reason)
            if key in self._audited:
                continue
            self._audited.add(key)
            self.db.execute("INSERT INTO candidates (ts,run,pm_id,kalshi_id,status,reason,checks) VALUES (?,?,?,?,?,?,?)",
                            (time.time(), self.run_id, r.pm_id, r.kalshi_id, r.status, r.reason,
                             json.dumps([[c.name, c.ok, c.detail] for c in r.checks])))
            if self.audit:
                log(f"[candidate] {r.status:8} pm {r.pm_id} | kalshi {r.kalshi_id or '-'} | {r.reason}")
        self.db.commit()

    # ---- orders (live only)
    def _place(self, inst, n, price, action="buy", tif=None):
        if self.killed():
            return 0.0
        if inst.venue == "kalshi":
            got, _ = kalshi_order(self.kalshi, inst.market, action, inst.side, n, price, tif or "fill_or_kill")
            return float(got)
        code, resp = self.pm.order(inst.market, inst.side, action, n, price, tif or "TIME_IN_FORCE_FILL_OR_KILL")
        return float(self.pm.filled_qty(resp)) if code == 200 else 0.0

    def funds_ok(self, opp):
        need = {"kalshi": 0.0, "pm": 0.0}
        need[opp.leg_a.venue] += opp.cost_a + opp.fee_a
        need[opp.leg_b.venue] += opp.cost_b + opp.fee_b
        k = self.kalshi.balance_cents() / 100
        b = self.pm.balances().get("balances") or [{}]
        p = float(b[0].get("buyingPower") or 0)
        return k >= need["kalshi"] and p >= need["pm"], f"kalshi ${k:.2f} (need {need['kalshi']:.2f}), polymarket ${p:.2f} (need {need['pm']:.2f})"

    def unwind(self, leg, qty, entry_px):
        """Sell back `qty` contracts of a filled leg. Each try is an IOC at a lower price; the
        venue's reported fill count is what counts. Returns (sold, proceeds at the limit prices)."""
        sold, proceeds = 0.0, 0.0
        for i in range(self.cfg.unwind_attempts):
            px = max(0.01, round(entry_px - self.cfg.unwind_step * (i + 1), 2))
            got = min(self._place(leg, int(qty - sold), px, action="sell", tif=_IOC[leg.venue]), qty - sold)
            sold += got
            proceeds += got * px
            if sold >= qty:
                break
            time.sleep(0.2)
        return sold, proceeds

    def _unwound(self, leg, qty, entry_px, why, log):
        sold, proceeds = self.unwind(leg, qty, entry_px)
        realized = proceeds - sold * entry_px                 # negative: the cost of getting out
        if sold < qty:
            left = qty - sold
            self.trip_kill(f"unwind not verified: {left:g} contracts of {leg.venue} {leg.market} {leg.side.upper()} still open", log)
            return "unwind_failed", f"{why}; sold back {sold:g}/{qty:g}; {left:g} STILL OPEN, close by hand", realized
        return "unwound", f"{why}; sold back {sold:g}/{qty:g} (verified by fill count), cost ${-realized:.2f}", realized

    def execute(self, pair, opp, log=print):
        """Returns (status, detail, realized P&L from any unwind)."""
        ok, why = self.funds_ok(opp)
        if not ok:
            return "no_funds", why, 0.0
        # thinner leg first: it is the one most likely to vanish
        legs = sorted([(opp.leg_a, opp.limit_a, opp.depth_a), (opp.leg_b, opp.limit_b, opp.depth_b)], key=lambda x: x[2])
        (l1, p1, _), (l2, p2, _) = legs
        f1 = self._place(l1, opp.n, p1)
        if f1 < opp.n:
            if f1 > 0:                                        # a fill-or-kill should never part-fill; do not keep it
                return self._unwound(l1, f1, p1, f"leg1 part-filled {f1:g}/{opp.n}", log)
            return "leg1_not_filled", f"{l1.venue} filled 0/{opp.n}", 0.0
        deadline = time.time() + self.cfg.leg_timeout_s
        f2 = self._place(l2, opp.n, p2)
        retry = round(p2 + self.cfg.max_unwind_loss, 2)
        retried = False
        while f2 < opp.n and time.time() < deadline and p1 + retry <= 1 + self.cfg.max_unwind_loss and not self.killed():
            retried = True
            f2 += self._place(l2, int(opp.n - f2), retry, tif=_IOC[l2.venue])
            if f2 < opp.n:
                time.sleep(0.3)
        if f2 >= opp.n:
            return "filled", (f"leg2 retried at {retry}" if retried else ""), 0.0
        return self._unwound(l1, opp.n - f2, p1, f"leg2 filled {f2:g}/{opp.n} within {self.cfg.leg_timeout_s:g}s", log)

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
                    self.record(pair, opp, 0, "suspect", "edge too large to be a real arb")
                    log(f"[suspect] {pair.label}: {opp.edge * 100:.0f}c/pair is not plausible; likely a mismatched pair "
                        f"({opp.leg_a.venue} {opp.leg_a.market} / {opp.leg_b.venue} {opp.leg_b.market}); skipped")
                continue
            if time.time() - self._seen.get(key, 0) < 30:
                continue          # same opportunity: record once per 30 s
            self._seen[key] = time.time()
            msg = (f"{pair.label}: buy {opp.leg_a.venue} {opp.leg_a.side.upper()} @{opp.limit_a:.3f} + "
                   f"{opp.leg_b.venue} {opp.leg_b.side.upper()} @{opp.limit_b:.3f} x{opp.n} -> cost ${opp.total_cost:.2f}, "
                   f"net {opp.net_cost_per_pair * 100:.1f}c/pair after fees and slippage, profit ${opp.profit:.2f}")
            if pair.status != "verified":     # the matcher could not fully verify this pair: never trade it
                why = "; ".join(f"{n}: {d}" for n, ok, d in pair.checks if ok is None)
                self.record(pair, opp, 0, "needs_review", why)
                log(f"[needs-review] {msg} | not traded: {why}")
                continue
            found += 1
            time.sleep(1.0)
            try:
                again = self.best(pair, self.books(pair))
            except Exception:  # noqa: BLE001
                again = None
            persisted = int(again is not None)
            msg = f"[{self.mode}] {msg}, still there 1s later: {bool(persisted)}"
            if not self.cfg.live:
                self.record(pair, opp, persisted, "paper"); log(msg); continue
            if self.killed():
                self.record(pair, opp, persisted, "killed"); log(msg + " -> kill switch is on"); return found
            if not again:
                self.record(pair, opp, 0, "gone"); log(msg + " -> skipped, gone"); continue
            if self.loss_today() >= self.cfg.daily_loss_limit:
                self.record(pair, again, 1, "loss_limit"); log(msg + f" -> daily loss limit ${self.cfg.daily_loss_limit:.2f} reached"); continue
            if self.spent_today() + again.total_cost > self.cfg.daily_cost_cap:
                self.record(pair, again, 1, "cap"); log(msg + " -> daily cap"); continue
            if self.open_exposure() + again.total_cost > self.cfg.max_open_exposure:
                self.record(pair, again, 1, "exposure_cap"); log(msg + " -> open exposure cap"); continue
            status, detail, realized = self.execute(pair, again, log)
            self.record(pair, again, 1, status, detail, realized)
            log(msg + f" -> {status} {detail}")
        return found

    def run(self, minutes=None, log=print):
        end = time.time() + minutes * 60 if minutes else float("inf")
        pairs, refreshed = [], 0
        log(f"[start] mode={self.mode} sports={self.cfg.sports} events(review)={self.cfg.events} crypto={self.cfg.crypto} "
            f"min_edge={self.cfg.min_edge} slippage={self.cfg.slippage}")
        last_events = 0
        while time.time() < end:
            if self.killed():
                log(f"[KILL] kill switch is on ({self.cfg.kill_file} or {KILL_ENV}); stopping.")
                break
            if time.time() - refreshed > 60:
                pairs = []
                try:
                    if self.cfg.crypto:
                        pairs += crypto_pairs(self.pm, self.ks)
                    if self.cfg.sports:
                        gp, audit = game_pairs(self.pm, self.ks, self.cfg)
                        pairs += gp
                        self.log_audit(audit, log)
                except Exception as e:  # noqa: BLE001
                    log(f"[match] {type(e).__name__}: {str(e)[:150]}")
                refreshed = time.time()
                ver = sum(p.status == "verified" for p in pairs)
                log(f"[match] {len(pairs)} matched markets ({ver} verified, {len(pairs) - ver} review-only): "
                    + ", ".join(p.label for p in pairs[:8]))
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
    con = open_db(db)
    for mode in ("paper", "live"):
        rows = con.execute("SELECT kind, COUNT(*), SUM(profit), AVG(edge), SUM(persisted_1s), SUM(total_cost) FROM opps "
                           "WHERE mode=? AND status NOT IN ('suspect','needs_review') GROUP BY kind", (mode,)).fetchall()
        for kind, n, prof, edge, pers, cost in rows:
            print(f"{mode:5} {kind:7} {n:>4} opportunities | locked profit ${prof or 0:.2f} on ${cost or 0:.2f} | "
                  f"avg edge {100 * (edge or 0):.1f}c/pair | still there after 1s: {pers or 0}/{n}")
        for st, n in con.execute("SELECT status, COUNT(*) FROM opps WHERE mode=? GROUP BY status", (mode,)):
            print(f"      status {st}: {n}")


def paper_report(db="data/arb.sqlite", out=print):
    """Forward-test summary: candidates by outcome, why rejects were rejected, verified locks,
    and estimated P&L after fees and slippage. Returns the numbers as a dict."""
    import json
    con = open_db(db)
    latest = {}
    for pm_id, k_id, status, reason, checks in con.execute(
            "SELECT pm_id, kalshi_id, status, reason, checks FROM candidates ORDER BY ts"):
        latest[pm_id] = (status, reason, checks)
    by_status, by_check = {}, {}
    for status, reason, checks in latest.values():
        by_status[status] = by_status.get(status, 0) + 1
        if status == "rejected":
            first = next((c[0] for c in json.loads(checks) if c[1] is False), "other")
            by_check[first] = by_check.get(first, 0) + 1
    q = lambda sql: con.execute(sql).fetchone()
    n_lock, n_held, cost, pnl = q("SELECT COUNT(*), COALESCE(SUM(persisted_1s),0), COALESCE(SUM(CASE WHEN persisted_1s=1 THEN total_cost END),0), "
                                  "COALESCE(SUM(CASE WHEN persisted_1s=1 THEN profit END),0) FROM opps "
                                  "WHERE mode='paper' AND status='paper' AND match_status='verified'")
    n_review = q("SELECT COUNT(*) FROM opps WHERE status='needs_review'")[0]
    n_suspect = q("SELECT COUNT(*) FROM opps WHERE status='suspect'")[0]
    out("Paper forward test")
    out(f"  games checked: {len(latest)} | matched and verified: {by_status.get('verified', 0)} | "
        f"needs review: {by_status.get('review', 0)} | rejected: {by_status.get('rejected', 0)}")
    for name, n in sorted(by_check.items(), key=lambda x: -x[1]):
        out(f"    rejected at '{name}': {n}")
    out(f"  verified locks seen: {n_lock} (still there 1s later: {n_held})")
    out(f"  estimated P&L on locks that held, after fees and slippage: ${pnl:.2f} on ${cost:.2f} staked")
    out(f"  priced but not counted: {n_review} needs-review, {n_suspect} suspect (edge too large to be real)")
    out("  A verified lock means the matcher checked sport, league, start time, both teams and that both")
    out("  venues' settlement terms make the two legs complementary. Paper fills are not guaranteed fills.")
    return {"games": len(latest), "by_status": by_status, "rejected_by_check": by_check, "verified_locks": n_lock,
            "locks_held": n_held, "est_pnl": pnl, "staked": cost, "needs_review": n_review, "suspect": n_suspect}
