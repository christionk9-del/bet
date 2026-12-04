"""Strict Kalshi <-> Polymarket US game matcher.

Two markets are only paired when every check below passes. Each check is recorded, so a
paper run can show why a candidate passed or failed.

  1. sport known on BOTH venues (explicit league map; unknown never equals unknown)
  2. same sport, and the venue's own metadata does not contradict the map
  3. same league / competition
  4. same event date (Kalshi ticker date or Polymarket slug date; team names are not enough)
  5. start times within a tolerance (default 3 hours)
  6. BOTH teams match on the full normalized name or a curated alias (never city alone,
     and never across sports)
  7. settlement terms parsed from both venues' rule text agree (scope, draws, reschedule
     window, void handling)
  8. the YES/NO legs are complementary: one pays exactly when the other loses.
     An NFL moneyline tie is an unhedged residual: the pair is flagged and stays
     "review", never "verified".

Result status: "verified" (may trade live), "review" (paper only, needs a human) or
"rejected".
"""
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# ------------------------------------------------------------------ leagues
# league id: (sport, draw possible in the winner market, Kalshi series tickers, Polymarket slug prefixes)
LEAGUES = {
    # basketball
    "nba": ("basketball", False, ("KXNBAGAME",), ("nba",)),
    "wnba": ("basketball", False, ("KXWNBAGAME",), ("wnba",)),
    "ncaamb": ("basketball", False, ("KXNCAAMBGAME",), ("cbb", "ncaab")),
    "ncaawb": ("basketball", False, ("KXNCAAWBGAME",), ("wcbb",)),
    "euroleague": ("basketball", False, ("KXEUROLEAGUEGAME",), ("eurolg",)),
    "nbl-australia": ("basketball", False, ("KXNBLGAME",), ("nbl",)),
    "bbl-germany": ("basketball", False, ("KXBBLGAME",), ("bbl",)),
    "korisliiga": ("basketball", False, ("KXKORISLIIGAGAME",), ("koris",)),
    "vtb": ("basketball", False, ("KXVTBGAME",), ("vtb",)),
    # hockey, baseball, American football
    "nhl": ("hockey", False, ("KXNHLGAME",), ("nhl",)),
    "mlb": ("baseball", False, ("KXMLBGAME",), ("mlb",)),
    "nfl": ("football", True, ("KXNFLGAME",), ("nfl",)),          # NFL games can end tied
    "ncaaf": ("football", False, ("KXNCAAFGAME",), ("cfb", "ncaaf")),
    # soccer (three-way: each team has its own Yes/No market, plus a draw market)
    "epl": ("soccer", True, ("KXEPLGAME",), ("epl",)),
    "laliga": ("soccer", True, ("KXLALIGAGAME",), ("lal",)),
    "bundesliga": ("soccer", True, ("KXBUNDESLIGAGAME",), ("bun",)),
    "bundesliga2": ("soccer", True, ("KXBUNDESLIGA2GAME",), ("bun2",)),
    "seriea": ("soccer", True, ("KXSERIEAGAME",), ("sea",)),
    "ligue1": ("soccer", True, ("KXLIGUE1GAME",), ("lg1",)),
    "ucl": ("soccer", True, ("KXUCLGAME",), ("ucl",)),
    "mls": ("soccer", True, ("KXMLSGAME",), ("mls",)),
    "efl-league-one": ("soccer", True, ("KXEFLL1GAME",), ("efl1",)),
    "efl-league-two": ("soccer", True, ("KXEFLL2GAME",), ("efl2",)),
    "liga-portugal": ("soccer", True, ("KXLIGAPORTUGALGAME",), ("ligpor",)),
    "ekstraklasa": ("soccer", True, ("KXEKSTRAKLASAGAME",), ("ekst",)),
    "austria-bundesliga": ("soccer", True, ("KXAUTBUNDESGAME",), ("atbl",)),
    "croatia-hnl": ("soccer", True, ("KXHNLGAME",), ("hnl",)),
    "slovenia-prvaliga": ("soccer", True, ("KXSVNPLGAME",), ("svnp",)),
    "bulgaria-first": ("soccer", True, ("KXBULFLGAME",), ("pvl",)),
    "uae-pro-league": ("soccer", True, ("KXUAEPLGAME",), ("uaepl",)),
    "indonesia-super-league": ("soccer", True, ("KXIDNSLGAME",), ("idnsl",)),
    "japan-j1": ("soccer", True, ("KXJLEAGUEGAME",), ("j1",)),
    "thai-league-1": ("soccer", True, ("KXTHAIL1GAME",), ("thai1",)),
    "malaysia-super-league": ("soccer", True, ("KXMYSLGAME",), ("mysl",)),
    # tennis
    "atp": ("tennis", False, ("KXATPMATCH",), ("atp",)),
    "wta": ("tennis", False, ("KXWTAMATCH",), ("wta",)),
    # listed on one venue only: mapped so the sport is known and cross-sport pairs are refused
    "cricket-t20-women": ("cricket", True, ("KXWT20MATCH",), ()),
    "cricket-t20-men": ("cricket", True, ("KXT20MATCH",), ()),
    "greek-cup": ("soccer", True, ("KXGRECUPGAME",), ()),
    "cyprus-first-division": ("soccer", True, (), ("cyp1",)),
}
WOMENS_LEAGUES = {"wnba", "ncaawb", "cricket-t20-women"}
_WOMENS = re.compile(r"\(w\)|\bwomen'?s?\b|\bladies\b|\bfemenil\b|\bfeminin", re.I)

KALSHI_LEAGUE = {s.upper(): lg for lg, v in LEAGUES.items() for s in v[2]}
PM_LEAGUE = {s.lower(): lg for lg, v in LEAGUES.items() for s in v[3]}

SPORT_WORDS = {"basketball": "basketball", "college-basketball": "basketball", "soccer": "soccer",
               "hockey": "hockey", "baseball": "baseball", "football": "football",
               "college-football": "football", "tennis": "tennis", "cricket": "cricket",
               "boxing": "boxing", "mma": "mma", "esports": "esports", "rugby": "rugby"}


def is_womens(game):
    """True when the league is a women's league or any name or title on the game marks it as women's."""
    if game.league in WOMENS_LEAGUES:
        return True
    texts = [game.title or "", game.id or ""] + [n for t in game.teams for n in t.names]
    return any(_WOMENS.search(x) for x in texts) or bool(re.search(r"(^|-)w(cbb|nba|t20)", (game.id or "").lower()))


def league_sport(league):
    return LEAGUES[league][0] if league in LEAGUES else None


def kalshi_league(series_ticker):
    """League id for a Kalshi series ticker, or None when it is not in the map."""
    return KALSHI_LEAGUE.get((series_ticker or "").upper())


def pm_league(slug):
    """League id for a Polymarket event slug ("nba-was-mia-2026-12-03") or league code."""
    return PM_LEAGUE.get((slug or "").lower().split("-")[0])


# ------------------------------------------------------------------ team names
AFFIXES = {"fc", "cf", "afc", "sc", "ac", "cd", "ud", "fk", "sk", "bk", "if", "sv", "ssc", "as", "rc", "club", "the"}
GENERIC = set("city town united real atletico athletic sporting state university college st saint san santa sao "
              "new los las north south east west de la el al of and".split())


def norm(name):
    """Full team name, normalized: no accents, punctuation or club affixes ("FC"). A "(W)" marker is
    kept, so a women's team never normalizes to the men's team of the same school."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    toks = re.sub(r"[^a-z0-9]+", " ", s).split()
    kept = [t for t in toks if t not in AFFIXES] or toks
    if kept and kept[-1] == "st":                      # "Arizona St." -> "arizona state"
        kept[-1] = "state"
    return " ".join(kept)


def _table(rows):
    out = {}
    for line in rows.strip().splitlines():
        canon, *aliases = [x.strip() for x in line.split("|")]
        out[norm(canon)] = {norm(a) for a in aliases} | {norm(canon)}
    return out


# Curated aliases for leagues where Kalshi labels a team by city ("Los Angeles L").
# canonical full name | Kalshi label | other accepted names
TEAM_ALIASES = {
    "nba": _table("""
Atlanta Hawks|Atlanta
Boston Celtics|Boston
Brooklyn Nets|Brooklyn
Charlotte Hornets|Charlotte
Chicago Bulls|Chicago
Cleveland Cavaliers|Cleveland
Dallas Mavericks|Dallas
Denver Nuggets|Denver
Detroit Pistons|Detroit
Golden State Warriors|Golden State
Houston Rockets|Houston
Indiana Pacers|Indiana
Los Angeles Clippers|Los Angeles C|LA Clippers
Los Angeles Lakers|Los Angeles L|LA Lakers
Memphis Grizzlies|Memphis
Miami Heat|Miami
Milwaukee Bucks|Milwaukee
Minnesota Timberwolves|Minnesota
New Orleans Pelicans|New Orleans
New York Knicks|New York
Oklahoma City Thunder|Oklahoma City
Orlando Magic|Orlando
Philadelphia 76ers|Philadelphia
Phoenix Suns|Phoenix
Portland Trail Blazers|Portland
Sacramento Kings|Sacramento
San Antonio Spurs|San Antonio
Toronto Raptors|Toronto
Utah Jazz|Utah
Washington Wizards|Washington
"""),
    "nfl": _table("""
Arizona Cardinals|Arizona
Atlanta Falcons|Atlanta
Baltimore Ravens|Baltimore
Buffalo Bills|Buffalo
Carolina Panthers|Carolina
Chicago Bears|Chicago
Cincinnati Bengals|Cincinnati
Cleveland Browns|Cleveland
Dallas Cowboys|Dallas
Denver Broncos|Denver
Detroit Lions|Detroit
Green Bay Packers|Green Bay
Houston Texans|Houston
Indianapolis Colts|Indianapolis
Jacksonville Jaguars|Jacksonville
Kansas City Chiefs|Kansas City
Las Vegas Raiders|Las Vegas
Los Angeles Chargers|Los Angeles C|LA Chargers
Los Angeles Rams|Los Angeles R|LA Rams
Miami Dolphins|Miami
Minnesota Vikings|Minnesota
New England Patriots|New England
New Orleans Saints|New Orleans
New York Giants|New York G|NY Giants
New York Jets|New York J|NY Jets
Philadelphia Eagles|Philadelphia
Pittsburgh Steelers|Pittsburgh
San Francisco 49ers|San Francisco
Seattle Seahawks|Seattle
Tampa Bay Buccaneers|Tampa Bay
Tennessee Titans|Tennessee
Washington Commanders|Washington
"""),
    "nhl": _table("""
Anaheim Ducks|Anaheim
Boston Bruins|Boston
Buffalo Sabres|Buffalo
Calgary Flames|Calgary
Carolina Hurricanes|Carolina
Chicago Blackhawks|Chicago
Colorado Avalanche|Colorado
Columbus Blue Jackets|Columbus
Dallas Stars|Dallas
Detroit Red Wings|Detroit
Edmonton Oilers|Edmonton
Florida Panthers|Florida
Los Angeles Kings|Los Angeles|LA Kings
Minnesota Wild|Minnesota
Montreal Canadiens|Montreal
Nashville Predators|Nashville
New Jersey Devils|New Jersey
New York Islanders|New York I
New York Rangers|New York R
Ottawa Senators|Ottawa
Philadelphia Flyers|Philadelphia
Pittsburgh Penguins|Pittsburgh
San Jose Sharks|San Jose
Seattle Kraken|Seattle
St. Louis Blues|St. Louis
Tampa Bay Lightning|Tampa Bay
Toronto Maple Leafs|Toronto
Utah Mammoth|Utah|Utah Hockey Club
Vancouver Canucks|Vancouver
Vegas Golden Knights|Vegas
Washington Capitals|Washington
Winnipeg Jets|Winnipeg
"""),
}
# Other clubs whose usual short name differs from the registered name (any league).
GLOBAL_ALIASES = _table("""
Tottenham Hotspur|Tottenham
Wolverhampton Wanderers|Wolverhampton|Wolves
Brighton and Hove Albion|Brighton|Brighton & Hove Albion
West Ham United|West Ham
Newcastle United|Newcastle
Nottingham Forest|Nottm Forest
Paris Saint-Germain|PSG|Paris Saint Germain|Paris SG
Bayern Munich|Bayern Munchen|FC Bayern Munchen
Borussia Dortmund|Dortmund
Borussia Monchengladbach|Monchengladbach|Gladbach
Internazionale|Inter Milan|Inter
Atletico Madrid|Atletico de Madrid
Athletic Club|Athletic Bilbao
Sporting CP|Sporting Lisbon
University at Albany|Albany
UConn|Connecticut
Texas|University of Texas
Montana State|Mont. State
Tennessee State|Tenn. State
""")


def _canon(table, name):
    n = norm(name)
    for canon, aliases in table.items():
        if n in aliases:
            return canon
    return None


def team_match(league, pm_names, kalshi_label):
    """How well a Polymarket team (all of its names) matches a Kalshi label.
    Returns "exact", "alias", "partial" (shared distinctive words only: review, never live) or None."""
    k = norm(kalshi_label)
    pn = [norm(x) for x in pm_names if x]
    if not k or not pn:
        return None
    table = TEAM_ALIASES.get(league)
    if table is not None:                # curated league: both sides must resolve to the same club
        kc = _canon(table, kalshi_label)
        pcs = {c for c in (_canon(table, x) for x in pm_names if x) if c}
        return "alias" if kc and pcs == {kc} else None
    if k == pn[0]:                       # pn[0] is the registered full name
        return "exact"
    kc = _canon(GLOBAL_ALIASES, kalshi_label)
    if kc and any(_canon(GLOBAL_ALIASES, x) == kc for x in pm_names if x):
        return "alias"
    if k in pn[1:]:                      # the venue's own short name ("Tottenham Hotspur")
        return "alias"
    kt, pt = set(k.split()), set(pn[0].split())
    shared = kt & pt
    if (kt <= pt or pt <= kt) and any(t not in GENERIC and len(t) > 2 for t in shared):
        return "partial"
    return None


# ------------------------------------------------------------------ settlement terms
@dataclass(frozen=True)
class Terms:
    scope: str = "unknown"          # "full_game" (overtime counts) | "regulation" | "unknown"
    draw: str = "not_stated"        # "separate_market" | "half" | "not_stated"
    resched_hours: int = None       # game must start within this many hours of the original time
    void: str = "unknown"           # "fair_price" | "unknown"
    retirement: str = "not_stated"  # tennis: "official_winner" | "other" | "not_stated"


_WORD_HOURS = {"two days": 48, "2 days": 48, "one day": 24, "two weeks": 336, "one week": 168}


def parse_terms(text, sport):
    """Read the settlement terms that matter for an arb out of a venue's rule text."""
    t = " ".join((text or "").lower().split())
    if not t:
        return Terms()
    if "90 minutes" in t or "does not include extra time" in t or "regulation time" in t:
        scope = "regulation"
    elif re.search(r"overtime (and any shootout )?(is|are) included", t) or "including overtime" in t:
        scope = "full_game"
    elif sport in ("basketball", "hockey", "baseball", "football") and "official final result" in t:
        scope = "full_game"
    elif sport == "tennis" and ("wins the" in t or "winner of the" in t):
        scope = "full_game"
    else:
        scope = "unknown"
    if "settle to tie" in t or 'market called "tie"' in t or "end in a draw" in t:
        draw = "separate_market"
    elif re.search(r"(tie|draw)[^.]*\$0?\.50", t):
        draw = "half"
    else:
        draw = "not_stated"
    hours = None
    m = re.search(r"(?:within|over) (\d+) hours", t)
    if m:
        hours = int(m.group(1))
    else:
        for words, h in _WORD_HOURS.items():
            if f"within {words}" in t:
                hours = h
                break
    void = "fair_price" if ("fair price" in t or "fair market price" in t) else "unknown"
    retirement = "not_stated"
    if "retire" in t:
        retirement = "official_winner" if "official winner" in t else "other"
    return Terms(scope, draw, hours, void, retirement)


def compare_terms(a, b, draw_possible):
    """(ok, detail). ok is True (terms agree), False (they differ) or None (could not verify)."""
    if a.scope == "unknown" or b.scope == "unknown":
        return None, f"scope not readable (kalshi {a.scope}, polymarket {b.scope})"
    if a.scope != b.scope:
        return False, f"scope differs: kalshi {a.scope}, polymarket {b.scope}"
    if a.resched_hours and b.resched_hours and a.resched_hours != b.resched_hours:
        return False, f"reschedule window differs: kalshi {a.resched_hours}h, polymarket {b.resched_hours}h"
    if a.retirement != b.retirement:
        if "not_stated" in (a.retirement, b.retirement):
            return None, f"retirement rule on one venue only (kalshi {a.retirement}, polymarket {b.retirement})"
        return False, f"retirement rule differs: kalshi {a.retirement}, polymarket {b.retirement}"
    if draw_possible and not (a.draw == b.draw and a.draw in ("separate_market", "half")):
        if "not_stated" in (a.draw, b.draw):
            return None, f"draw handling not readable (kalshi {a.draw}, polymarket {b.draw})"
        return False, f"draw handling differs: kalshi {a.draw}, polymarket {b.draw}"
    if not a.resched_hours or not b.resched_hours:
        return None, "reschedule window not readable on both venues"
    if a.void != "fair_price" or b.void != "fair_price":
        return None, "void/cancellation rule not readable on both venues"
    draw_note = {"separate_market": ", draws settle in a separate market",
                 "half": ", a tie settles at $0.50 per side on both venues"}.get(a.draw, "") if draw_possible else ""
    return True, f"{a.scope}, reschedule window {a.resched_hours}h, void -> each venue's fair price{draw_note}"


# ------------------------------------------------------------------ normalized games
@dataclass
class TeamSide:
    names: tuple            # all names the venue gives; names[0] is the full/registered one
    market: str             # Kalshi ticker, or Polymarket slug of this team's own Yes/No market
    role: str = None        # "home" | "away" | None (Kalshi does not publish it)


@dataclass
class Game:
    venue: str              # "kalshi" | "pm"
    id: str
    title: str
    league: str = None      # league id from the map, or None when unknown
    sport: str = None       # sport from the map, or None when unknown
    evidence: frozenset = frozenset()    # sports named by the venue's own metadata
    start: datetime = None
    start_exact: bool = True             # False when estimated from Kalshi's close/expiry times
    start_alts: tuple = ()               # other estimates of the start
    teams: list = field(default_factory=list)
    shape: str = "two_way"  # "two_way": one market per team OR one market with both teams; "three_way": + draw
    moneyline: str = None   # Polymarket two-sided market slug (YES = teams[0], NO = teams[1])
    draw_market: str = None
    terms: Terms = Terms()


def _ts(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


_MONTHS = {m: i for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), 1)}
_TICKER_DATE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})")
_SLUG_DATE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


def ticker_event_date(text):
    """'KXNBAGAME-26DEC03WASMIA' -> date(2026, 12, 3). None when the ticker has no date."""
    from datetime import date
    m = _TICKER_DATE.search(text or "")
    if not m or m.group(2) not in _MONTHS:
        return None
    try:
        return date(2000 + int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)))
    except ValueError:
        return None


def slug_event_date(text):
    """'nba-was-mia-2026-12-03' -> date(2026, 12, 3). None when the slug has no date."""
    from datetime import date
    m = _SLUG_DATE.search(text or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def game_event_date(game):
    """The venue's own event date. Ticker or slug wins; the Eastern start date is only a fallback.
    Two games are not the same event just because the team names match."""
    d = ticker_event_date(game.id) if game.venue == "kalshi" else slug_event_date(game.id)
    if d:
        return d
    if game.start:
        return game.start.astimezone(ET).date()
    return None


def _kalshi_start(market):
    """(start, exact, alternates). Kalshi has no start field: read it from the rule text when the
    time is given, otherwise estimate from expiry (start + about 3h) and close (start + 48h)."""
    text = market.get("rules_primary") or ""
    m = re.search(r"scheduled for ([A-Z][a-z]{2} \d{1,2}, \d{4}) at (\d{1,2}:\d{2} [AP]M) (E[SD]T)", text)
    if m:
        dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%b %d, %Y %I:%M %p").replace(tzinfo=ET)
        return dt.astimezone(timezone.utc), True, ()
    est = []
    if market.get("expected_expiration_time"):
        est.append(_ts(market["expected_expiration_time"]) - timedelta(hours=3))
    if market.get("close_time"):
        est.append(_ts(market["close_time"]) - timedelta(hours=48))
    return (est[0], False, tuple(est[1:])) if est else (None, False, ())


def kalshi_game(event, series_tags=None):
    """Normalize a Kalshi event (with nested markets) into a Game, or None if it is not a
    two-team winner event."""
    series = event.get("series_ticker") or event["event_ticker"].split("-")[0]
    league = kalshi_league(series)
    mk = [m for m in event.get("markets", []) if m.get("status") in ("active", "open")]
    is_tie = lambda m: m["ticker"].rsplit("-", 1)[-1].upper() in ("TIE", "DRAW") or \
        (m.get("yes_sub_title") or "").strip().lower() in ("tie", "draw")
    teams = [m for m in mk if not is_tie(m)]
    ties = [m for m in mk if is_tie(m)]
    if len(teams) != 2 or len(ties) > 1:
        return None
    ev = {SPORT_WORDS[t.lower()] for t in (series_tags or []) if t and t.lower() in SPORT_WORDS}
    for m in teams:
        for key in (m.get("custom_strike") or {}):
            w = key.split("_")[0].lower()
            if w in SPORT_WORDS:
                ev.add(SPORT_WORDS[w])
    start, exact, alts = _kalshi_start(teams[0])
    sport = league_sport(league)
    text = " ".join(filter(None, [teams[0].get("rules_primary"), teams[0].get("rules_secondary")]))
    return Game("kalshi", event["event_ticker"], event.get("title") or event["event_ticker"], league, sport,
                frozenset(ev), start, exact, alts,
                [TeamSide((m.get("yes_sub_title") or "",), m["ticker"]) for m in teams],
                "three_way" if ties else "two_way", None, ties[0]["ticker"] if ties else None,
                parse_terms(text, sport))


def pm_game(event):
    """Normalize a Polymarket US sports event into a Game, or None if it has no winner market."""
    league = pm_league(event.get("slug"))
    sport = league_sport(league)
    wins = [m for m in event.get("markets", []) if (m.get("sportsMarketType") or "").endswith("_winner")
            and m.get("marketType") in ("moneyline", "drawable_outcome") and m.get("active", True) and not m.get("closed")]
    if not wins:
        return None
    ev = set()
    for m in wins:
        w = (m.get("sportsMarketType") or "").split("_")[0]
        if w in SPORT_WORDS:
            ev.add(SPORT_WORDS[w])
    et = ((event.get("eventState") or {}).get("type") or "").lower()
    if et in SPORT_WORDS:
        ev.add(SPORT_WORDS[et])
    names = lambda t: tuple(x for x in (t.get("name"), t.get("safeName"), t.get("alias")) if x)
    start = _ts(wins[0].get("gameStartTime") or event.get("startTime"))
    g = Game("pm", event.get("slug") or "", event.get("title") or "", league, sport, frozenset(ev), start,
             terms=parse_terms(wins[0].get("description"), sport))
    ml = [m for m in wins if m.get("marketType") == "moneyline"]
    if ml:
        sides = ml[0].get("marketSides", [])
        if len(ml) != 1 or len(sides) != 2 or not all(s.get("team") for s in sides):
            return None
        sides = sorted(sides, key=lambda s: not s.get("long"))        # YES (long) team first
        g.teams = [TeamSide(names(s["team"]), ml[0]["slug"], s["team"].get("ordering")) for s in sides]
        g.moneyline, g.shape = ml[0]["slug"], "two_way"
        return g
    seen = set()
    for m in wins:                                                     # soccer: one Yes/No market per outcome
        team = next((s.get("team") for s in m.get("marketSides", []) if s.get("team")), None)
        if team is None:
            g.draw_market = m["slug"]
        elif team.get("name") not in seen:
            seen.add(team.get("name"))
            g.teams.append(TeamSide(names(team), m["slug"]))
    if len(g.teams) != 2:
        return None
    g.shape = "three_way"
    return g


# ------------------------------------------------------------------ the match
@dataclass
class Check:
    name: str
    ok: object          # True | False | None (could not verify -> review)
    detail: str = ""


@dataclass
class Leg:
    venue: str
    market: str
    side: str           # "yes" | "no"
    pays_on: str        # "A" | "B"


@dataclass
class Matched:
    label: str
    legs: list          # Leg objects; any A-leg plus any B-leg on the other venue pays exactly $1


@dataclass
class MatchResult:
    status: str                     # "verified" | "review" | "rejected"
    checks: list
    pairs: list = field(default_factory=list)
    kalshi_id: str = ""
    pm_id: str = ""

    @property
    def reason(self):
        bad = [c for c in self.checks if c.ok is False] or [c for c in self.checks if c.ok is None]
        return "; ".join(f"{c.name}: {c.detail}" for c in bad) or "all checks passed"


def match_game(kg, pg, start_tolerance_hours=3.0, mens_only=True):
    """Run every check on a Kalshi game and a Polymarket game. Stops at the first hard failure."""
    checks = []
    res = MatchResult("rejected", checks, kalshi_id=kg.id, pm_id=pg.id)

    def fail(name, detail):
        checks.append(Check(name, False, detail))
        return res

    # 1-3: sport and league, known on both sides and equal
    if not kg.sport or not pg.sport:
        return fail("sport", f"unknown sport (kalshi {kg.sport or 'unknown'}, polymarket {pg.sport or 'unknown'}); "
                             "unknown never matches")
    if kg.sport != pg.sport:
        return fail("sport", f"kalshi {kg.sport} vs polymarket {pg.sport}")
    for g in (kg, pg):
        if g.evidence and g.evidence != {g.sport}:
            return fail("sport", f"{g.venue} metadata says {sorted(g.evidence)}, league map says {g.sport}")
    checks.append(Check("sport", True, kg.sport))
    if kg.league != pg.league:
        return fail("league", f"kalshi {kg.league} vs polymarket {pg.league}")
    checks.append(Check("league", True, kg.league))
    if mens_only and (is_womens(kg) or is_womens(pg)):
        return fail("mens_only", f"women's game ({kg.title} / {pg.title}); only men's sports are scanned")

    # 4: event date. Same city or nickname on another sport, or the next time those teams play,
    # is not this game. A 3-hour start window is not a substitute for the date on the ticker/slug.
    kd, pd_ = game_event_date(kg), game_event_date(pg)
    if not kd or not pd_:
        return fail("event_date", f"event date missing (kalshi {kd or 'unknown'}, polymarket {pd_ or 'unknown'})")
    if kd != pd_:
        return fail("event_date", f"kalshi {kd.isoformat()} vs polymarket {pd_.isoformat()}; "
                                  "matching team names do not make these the same event")
    checks.append(Check("event_date", True, kd.isoformat()))

    # 5: start time
    if not kg.start or not pg.start:
        return fail("start_time", "start time missing")
    gaps = [abs((s - pg.start).total_seconds()) / 3600 for s in (kg.start, *kg.start_alts)]
    gap = min(gaps)
    if gap > start_tolerance_hours:
        return fail("start_time", f"{gap:.1f}h apart (limit {start_tolerance_hours:g}h)")
    checks.append(Check("start_time", True, f"{gap:.1f}h apart" + ("" if kg.start_exact else " (Kalshi start estimated)")))

    # 5: both teams, one-to-one
    grid = [[team_match(kg.league, p.names, k.names[0]) for k in kg.teams] for p in pg.teams]
    if grid[0][0] and grid[1][1] and not (grid[0][1] or grid[1][0]):
        order = (0, 1)
    elif grid[0][1] and grid[1][0] and not (grid[0][0] or grid[1][1]):
        order = (1, 0)
    else:
        pn, kn = [p.names[0] for p in pg.teams], [k.names[0] for k in kg.teams]
        why = "ambiguous" if all(any(r) for r in grid) else "both teams must match on the full name or a curated alias"
        return fail("teams", f"{why}: polymarket {pn} vs kalshi {kn}")
    kinds = [grid[0][order[0]], grid[1][order[1]]]
    teams_ok = None if "partial" in kinds else True
    checks.append(Check("teams", teams_ok,
                        "; ".join(f"{pg.teams[i].names[0]} = {kg.teams[order[i]].names[0]} ({kinds[i]})" for i in (0, 1))
                        + "; home/away not compared (Kalshi does not publish it)"))

    # 6: settlement terms
    draw_possible = LEAGUES[kg.league][1]
    ok, detail = compare_terms(kg.terms, pg.terms, draw_possible)
    checks.append(Check("settlement", ok, detail))
    if ok is False:
        return res

    # 7: complementary outcomes
    pairs = []
    if pg.shape == "two_way" and kg.shape == "two_way":
        half = kg.terms.draw == pg.terms.draw == "half"
        if draw_possible and not half:
            return fail("complementary", "a draw is possible, so 'team A wins' and 'team B wins' do not cover every outcome")
        ka, kb = kg.teams[order[0]].market, kg.teams[order[1]].market
        pairs.append(Matched(pg.title or pg.id, [
            Leg("pm", pg.moneyline, "yes", "A"), Leg("pm", pg.moneyline, "no", "B"),
            Leg("kalshi", ka, "yes", "A"), Leg("kalshi", ka, "no", "B"),
            Leg("kalshi", kb, "yes", "B"), Leg("kalshi", kb, "no", "A")]))
        if draw_possible:
            # Both texts can say a tie pays $0.50 a side. That is NOT a locked $1: a tie is a
            # third outcome, and the two venues can settle it differently. Flag it and stay in
            # review so live mode never treats the pair as covered.
            checks.append(Check("complementary", True,
                                "tie wording is $0.50 per side on both texts; that is not a locked payout"))
            checks.append(Check("tie_risk", None,
                                "NFL moneyline tie is an unhedged risk and is flagged, not traded live. "
                                "Do not describe this pair as guaranteed."))
        else:
            checks.append(Check("complementary", True, "no draw possible: A wins / B wins cover every outcome"))
    elif pg.shape == "three_way" and kg.shape == "three_way":
        both = lambda label, pslug, ktick: Matched(label, [
            Leg("pm", pslug, "yes", "A"), Leg("pm", pslug, "no", "B"),
            Leg("kalshi", ktick, "yes", "A"), Leg("kalshi", ktick, "no", "B")])
        for i in (0, 1):
            pairs.append(both(f"{pg.title} [{pg.teams[i].names[0]} wins]", pg.teams[i].market, kg.teams[order[i]].market))
        if pg.draw_market and kg.draw_market:
            pairs.append(both(f"{pg.title} [draw]", pg.draw_market, kg.draw_market))
        checks.append(Check("complementary", True, "same yes/no question on both venues (team wins in regulation)"))
    else:
        return fail("complementary", f"market shapes differ (kalshi {kg.shape}, polymarket {pg.shape})")

    res.pairs = pairs
    res.status = "verified" if all(c.ok is True for c in checks) else "review"
    return res
