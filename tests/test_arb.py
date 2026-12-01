from datetime import datetime, timezone

from kalshi_bot import arb


def test_fees_and_rebate():
    cfg = arb.ArbConfig()
    assert arb.kalshi_fee(10, 0.5) == 0.18                      # 0.07*10*.25 = 0.175 -> 0.18
    before = datetime(2026, 12, 1, tzinfo=timezone.utc); after = datetime(2027, 1, 2, tzinfo=timezone.utc)
    assert abs(arb.pm_coef(cfg, before) - 0.0695 * 0.3) < 1e-12 and arb.pm_coef(cfg, after) == 0.0695


def test_book_parsing_both_venues():
    k = arb.kalshi_asks({"orderbook_fp": {"yes_dollars": [["0.40", "5"], ["0.42", "3"]], "no_dollars": [["0.55", "7"]]}})
    assert [(l.price, l.qty) for l in k["yes"]] == [(0.45, 7.0)]            # 1 - best NO bid
    assert [(l.price, l.qty) for l in k["no"]] == [(0.58, 3.0), (0.6, 5.0)]
    p = arb.pm_asks({"marketData": {"bids": [{"px": {"value": "0.47"}, "qty": "10"}],
                                    "offers": [{"px": {"value": "0.50"}, "qty": "4"}]}})
    assert p["yes"][0].price == 0.5 and p["no"][0].price == 0.53 and p["no"][0].qty == 10


def test_arb_found_only_when_cheaper_than_a_dollar():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=50, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    good = arb.price_pair("x", a, [arb.Level(0.45, 10)], b, [arb.Level(0.50, 6), arb.Level(0.52, 10)], cfg,
                          datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert good and good.n == 6 and good.edge > 0.01     # 0.45+0.50 clears; 0.45+0.52 is 99.3c after fees, stops
    assert good.total_cost < good.n
    bad = arb.price_pair("x", a, [arb.Level(0.50, 10)], b, [arb.Level(0.50, 10)], cfg)
    assert bad is None                                                      # $1.00 + fees: no arb


def test_caps_limit_size():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=5, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    o = arb.price_pair("x", a, [arb.Level(0.40, 100)], b, [arb.Level(0.40, 100)], cfg)
    assert o.n == 5
    cfg2 = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=100, max_cost=4.0)
    o2 = arb.price_pair("x", a, [arb.Level(0.40, 100)], b, [arb.Level(0.40, 100)], cfg2)
    assert o2.total_cost <= 4.0 + 0.05


def test_team_matching():
    sides = [{"long": True, "team": {"name": "Los Angeles Lakers", "abbreviation": "lal", "alias": "Lakers"}},
             {"long": False, "team": {"name": "Memphis Grizzlies", "abbreviation": "mem", "alias": "Grizzlies"}}]
    km = [{"ticker": "K-LAL", "yes_sub_title": "Los Angeles L"}, {"ticker": "K-MEM", "yes_sub_title": "Memphis"}]
    assert arb.match_teams(km, sides) == {"K-LAL": "A", "K-MEM": "B"}
    clip = [{"long": True, "team": {"name": "Los Angeles Clippers"}}, {"long": False, "team": {"name": "Los Angeles Lakers"}}]
    km2 = [{"ticker": "C", "yes_sub_title": "Los Angeles C"}, {"ticker": "L", "yes_sub_title": "Los Angeles L"}]
    assert arb.match_teams(km2, clip) == {"C": "A", "L": "B"}
    assert arb.match_teams([{"ticker": "X", "yes_sub_title": "Boston"}, {"ticker": "Y", "yes_sub_title": "Boston"}], sides) is None


def test_pm_order_body_uses_yes_price_for_no(monkeypatch):
    pm = arb.PolyClient()
    pm._key = type("K", (), {"sign": lambda self, m: b"sig"})(); pm.key_id = "kid"
    sent = {}
    class R:
        status_code = 200; content = b"{}"
        def json(self): return {}
    def post(url, json=None, headers=None, timeout=None):
        sent.update(json=json, headers=headers, url=url); return R()
    monkeypatch.setattr(pm.s, "post", post)
    pm.order("slug-x", "no", "buy", 7, 0.83)
    assert sent["json"]["price"]["value"] == "0.1700" and sent["json"]["intent"] == "ORDER_INTENT_BUY_SHORT"
    assert sent["json"]["tif"] == "TIME_IN_FORCE_FILL_OR_KILL" and "Idempotency-Key" in sent["headers"]
    assert sent["headers"]["X-PM-Access-Key"] == "kid"


def test_generic_club_words_do_not_match():
    lecce = {"name": "US Lecce", "abbreviation": "lec"}
    assert arb.team_score("Lecce", lecce) == 1 + 2 or arb.team_score("Lecce", lecce) >= 1
    assert arb.team_score("Atalanta BC", lecce) == 0            # "US"/"BC" must not link different clubs
    assert arb.team_score("Sportivo San Lorenzo", {"name": "Sportivo Ameliano"}) == 0
    assert arb.team_score("Real Madrid", {"name": "Real Sociedad"}) == 0


def test_implausible_edge_is_flagged_as_suspect():
    cfg = arb.ArbConfig(min_edge=0.01, min_profit=0.0, max_contracts=5, max_cost=100)
    a = arb.Instrument("kalshi", "K", "yes", "A"); b = arb.Instrument("pm", "P", "no", "B")
    fake = arb.price_pair("x", a, [arb.Level(0.20, 50)], b, [arb.Level(0.20, 50)], cfg)   # 60c edge
    assert fake is not None and fake.suspect
    real = arb.price_pair("x", a, [arb.Level(0.46, 50)], b, [arb.Level(0.50, 50)], cfg)   # about 1.7c edge after fees
    assert real is not None and not real.suspect


def test_event_title_overlap_is_strict():
    assert arb.title_overlap("Will Kash Patel be out as FBI Director?", "Kash Patel out as FBI Director") > 0.7
    assert arb.title_overlap("Prime Minister of Sweden after the next election", "Prime Minister of India after next general election") < 0.7


def test_san_and_generic_words_never_match_us_teams():
    sf = {"name": "San Francisco 49ers", "abbreviation": "sf", "alias": "49ers"}
    assert arb.team_score("Sportivo San Lorenzo", sf) == 0


def test_sport_family_blocks_cross_sport_matches():
    from kalshi_bot.arb import sport_family, pm_family
    assert sport_family("KXATPCHALLENGERMATCH") == "tennis"
    assert sport_family("KXVALORANTGAME") == "esports"
    assert sport_family("KXEBASKETBALLGAME") == "esports"
    assert sport_family("KXEPLGAME") == "other"
    assert pm_family({"slug": "atc-efl2-bar-rot-2026-12-01-bar"}, {"slug": "efl2-bar-rot", "tags": [{"label": "Soccer"}]}) == "other"
    assert pm_family({"slug": "atc-atp-sin-alc-2026-12-01"}, {"tags": [{"label": "Tennis"}]}) == "tennis"
