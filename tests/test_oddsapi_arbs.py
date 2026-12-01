from kalshi_bot import oddsapi_arbs as oa


def game(books):
    return {"home_team": "Home", "away_team": "Away", "bookmakers": books}


def bk(name, market, outcomes):
    return {"key": name, "title": name, "markets": [{"key": market, "outcomes": outcomes}]}


def test_h2h_two_way_arb_and_stakes():
    g = game([bk("A", "h2h", [{"name": "Home", "price": 2.10}, {"name": "Away", "price": 1.70}]),
              bk("B", "h2h", [{"name": "Home", "price": 1.80}, {"name": "Away", "price": 2.05}])])
    arbs = oa.find_arbs([g], min_pct=0.1)
    assert len(arbs) == 1 and abs(arbs[0].profit_pct - 3.74) < 0.05      # 1/2.10 + 1/2.05 = 0.964 -> 3.74%
    stakes = arbs[0].stakes(100)
    assert abs(sum(s for _, s, _ in stakes) - 100) < 1e-9
    assert abs(stakes[0][2] - stakes[1][2]) < 1e-9                        # same return either way


def test_no_arb_when_prices_are_efficient():
    g = game([bk("A", "h2h", [{"name": "Home", "price": 1.91}, {"name": "Away", "price": 1.91}])])
    assert oa.find_arbs([g]) == []


def test_totals_need_same_line_and_spreads_opposite_teams():
    g = game([bk("A", "totals", [{"name": "Over", "price": 2.2, "point": 220.5}, {"name": "Under", "price": 1.6, "point": 220.5}]),
              bk("B", "totals", [{"name": "Over", "price": 1.6, "point": 221.5}, {"name": "Under", "price": 2.2, "point": 221.5}])])
    assert oa.find_arbs([g]) == []                                        # 2.2 Over 220.5 vs 2.2 Under 221.5: different lines
    g2 = game([bk("A", "spreads", [{"name": "Home", "price": 2.1, "point": -3.5}, {"name": "Away", "price": 1.7, "point": 3.5}]),
               bk("B", "spreads", [{"name": "Home", "price": 1.7, "point": -3.5}, {"name": "Away", "price": 2.1, "point": 3.5}])])
    arbs = oa.find_arbs([g2], min_pct=0.1)
    assert len(arbs) == 1 and arbs[0].market == "spreads" and abs(arbs[0].margin - (1 - 2 / 2.1)) < 1e-9


def test_three_way_soccer():
    g = game([bk("A", "h2h", [{"name": "Home", "price": 3.4}, {"name": "Draw", "price": 3.0}, {"name": "Away", "price": 2.2}]),
              bk("B", "h2h", [{"name": "Home", "price": 2.5}, {"name": "Draw", "price": 3.6}, {"name": "Away", "price": 3.1}])])
    arbs = oa.find_arbs([g], min_pct=0.1)                                 # 1/3.4+1/3.6+1/3.1 = 0.894
    assert len(arbs) == 1 and arbs[0].profit_pct > 10
