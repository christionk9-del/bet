"""Regression tests for the strict Kalshi <-> Polymarket matcher. Fixtures copy the shape of
real API responses from both venues."""
from datetime import datetime, timedelta, timezone

from kalshi_bot import matcher as M

T0 = datetime(2026, 12, 4, 0, 30, tzinfo=timezone.utc)
K_BASKET = ("If {t} wins the {a} vs {b} Pro Basketball game originally scheduled for Dec 3, 2026, then the market resolves to Yes.",
            "If the game is postponed but begins within 48 hours of its originally scheduled start time, the market will remain "
            "open and resolve based on the official final result. If the game is cancelled or not started within 48 hours of "
            "its originally scheduled start, all markets will resolve to a fair price.")
K_SOCCER = ("If {t} wins the {a} vs {b} professional soccer game originally scheduled for Dec 3, 2026 after 90 minutes plus "
            "stoppage time (does not include extra time or penalties), then the market resolves to Yes.",
            'If the game ends in a tie, the market called "Tie" resolves to Yes. If the game is cancelled or rescheduled to '
            "over 48 hours away, the market will resolve to a fair price in accordance with the rules.")
PM_BASKET = ("This market will settle to the winner of the game. Overtime is included if played. If the game is delayed, "
             "postponed, suspended or otherwise rescheduled to a date and time not within two days of the originally "
             "scheduled date and time, the market will settle to the last fair market price.")
PM_SOCCER = ("This market will settle to the winner at the end of 90 minutes plus stoppage time. If the match is tied "
             "following 90 minutes plus stoppage time, the market will settle to Tie. If the match is delayed, postponed, "
             "suspended or otherwise rescheduled to a date and time not within 48 hours of the originally scheduled date "
             "and time, the market will settle to the last fair market price.")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def kalshi_event(series, teams, start=T0, sport_key="basketball_team", rules=K_BASKET, tie=False, code="26DEC03XXXYYY"):
    a, b = teams[0][1], teams[1][1]
    def market(suffix, label):
        return {"ticker": f"{series}-{code}-{suffix}", "yes_sub_title": label, "status": "active",
                "expected_expiration_time": iso(start + timedelta(hours=3)), "close_time": iso(start + timedelta(hours=48)),
                "rules_primary": rules[0].format(t=label, a=a, b=b), "rules_secondary": rules[1],
                "custom_strike": {sport_key: "id"} if sport_key else {}}
    mk = [market(c, n) for c, n in teams]
    if tie:
        mk.append(market("TIE", "Tie"))
    return {"event_ticker": f"{series}-{code}", "series_ticker": series, "title": f"{a} vs {b}", "markets": mk}


def pm_team(name, abbr, league, ordering):
    return {"name": name, "abbreviation": abbr, "league": league, "safeName": name, "alias": name, "ordering": ordering}


def pm_moneyline(league, long_team, short_team, start=T0, sport="basketball", rules=PM_BASKET):
    slug = f"{league}-{long_team[1]}-{short_team[1]}-2026-12-03"
    sides = [{"long": True, "description": long_team[0], "team": pm_team(*long_team, league, "away")},
             {"long": False, "description": short_team[0], "team": pm_team(*short_team, league, "home")}]
    return {"slug": slug, "title": f"{long_team[0]} vs. {short_team[0]}", "startTime": iso(start),
            "markets": [{"slug": "aec-" + slug, "sportsMarketType": f"{sport}_team_full_game_winner", "marketType": "moneyline",
                         "gameStartTime": iso(start), "description": rules, "marketSides": sides, "active": True}]}


def pm_soccer(league, home, away, start=T0, rules=PM_SOCCER):
    slug = f"{league}-{home[1]}-{away[1]}-2026-12-03"
    def market(suffix, team):
        t = pm_team(*team, league, "home") if team else None
        return {"slug": f"atc-{slug}-{suffix}", "sportsMarketType": "soccer_team_full_time_winner", "marketType": "drawable_outcome",
                "gameStartTime": iso(start), "description": rules, "active": True,
                "marketSides": [{"long": True, "description": "Yes", "team": t}, {"long": False, "description": "No", "team": t}]}
    return {"slug": slug, "title": f"{home[0]} vs. {away[0]}", "startTime": iso(start),
            "markets": [market(home[1], home), market("draw", None), market(away[1], away)]}


def run(kev, pev, tags=None, tol=3.0):
    return M.match_game(M.kalshi_game(kev, tags), M.pm_game(pev), tol)


# ---- the two bugs that reached the paper log
def test_cricket_heat_scorchers_never_matches_nbl_bullets_wildcats():
    kev = kalshi_event("KXWT20MATCH", [("BH", "Brisbane Heat"), ("PS", "Perth Scorchers")], sport_key="cricket_team")
    pev = pm_moneyline("nbl", ("Brisbane Bullets", "bri"), ("Perth Wildcats", "per"))
    r = run(kev, pev, ["Cricket"])
    assert r.status == "rejected" and r.pairs == []
    assert r.checks[-1].name == "sport" and "cricket" in r.checks[-1].detail and "basketball" in r.checks[-1].detail
    # even inside one league, a shared city is not a team match
    assert M.team_match("nbl-australia", ("Brisbane Bullets",), "Brisbane Heat") is None
    assert M.team_match("nbl-australia", ("Perth Wildcats",), "Perth Scorchers") is None


def test_t20_ticker_is_classified_as_cricket_not_unknown():
    assert M.kalshi_league("KXWT20MATCH") == "cricket-t20-women" and M.league_sport("cricket-t20-women") == "cricket"
    assert M.kalshi_league("KXNBLGAME") == "nbl-australia" and M.league_sport("nbl-australia") == "basketball"
    assert M.kalshi_league("KXBBLGAME") == "bbl-germany"        # basketball Bundesliga, not cricket's Big Bash


def test_two_different_aek_clubs_never_match():
    kev = kalshi_event("KXGRECUPGAME", [("AEK", "AEK Athens"), ("AST", "Asteras Tripolis")], sport_key="soccer_team",
                       rules=K_SOCCER, tie=True)
    pev = pm_soccer("cyp1", ("AEK Larnaca", "ala"), ("AEL Limassol", "lim"))
    r = run(kev, pev, ["Soccer"])
    assert r.status == "rejected" and r.checks[-1].name == "league"
    # same competition (e.g. a European tie): still two different clubs
    kev2 = kalshi_event("KXUCLGAME", [("AEK", "AEK Athens"), ("OLY", "Olympiacos")], sport_key="soccer_team", rules=K_SOCCER, tie=True)
    pev2 = pm_soccer("ucl", ("AEK Larnaca", "ala"), ("Olympiacos", "oly"))
    r2 = run(kev2, pev2, ["Soccer"])
    assert r2.status == "rejected" and r2.checks[-1].name == "teams"
    assert M.team_match("ucl", ("AEK Larnaca",), "AEK Athens") is None
    assert M.team_match("ucl", ("AEK Larnaca",), "AEK") == "partial"      # a bare "AEK" is review-only, never verified


# ---- the good path
def test_known_good_nba_pair_matches_and_is_complementary():
    kev = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], code="26DEC03WASMIA")
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    r = run(kev, pev, ["Basketball"])
    assert r.status == "verified" and all(c.ok is True for c in r.checks)
    assert [c.name for c in r.checks] == ["sport", "league", "event_date", "start_time", "teams", "settlement", "complementary"]
    legs = {(l.venue, l.market, l.side): l.pays_on for l in r.pairs[0].legs}
    assert legs[("pm", "aec-nba-was-mia-2026-12-03", "yes")] == "A" and legs[("pm", "aec-nba-was-mia-2026-12-03", "no")] == "B"
    assert legs[("kalshi", "KXNBAGAME-26DEC03WASMIA-WAS", "yes")] == "A" and legs[("kalshi", "KXNBAGAME-26DEC03WASMIA-WAS", "no")] == "B"
    assert legs[("kalshi", "KXNBAGAME-26DEC03WASMIA-MIA", "yes")] == "B" and legs[("kalshi", "KXNBAGAME-26DEC03WASMIA-MIA", "no")] == "A"


def test_nba_match_does_not_depend_on_listing_order():
    kev = kalshi_event("KXNBAGAME", [("MIA", "Miami"), ("WAS", "Washington")])
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    r = run(kev, pev)
    legs = {(l.market.rsplit("-", 1)[-1], l.side): l.pays_on for l in r.pairs[0].legs if l.venue == "kalshi"}
    assert r.status == "verified" and legs[("WAS", "yes")] == "A" and legs[("MIA", "yes")] == "B"


def test_soccer_three_way_pairs_the_same_question_only():
    kev = kalshi_event("KXEPLGAME", [("TOT", "Tottenham"), ("FUL", "Fulham")], sport_key="soccer_team", rules=K_SOCCER, tie=True)
    pev = pm_soccer("epl", ("Tottenham Hotspur FC", "tot"), ("Fulham FC", "ful"))
    r = run(kev, pev, ["Soccer"])
    assert r.status == "verified" and len(r.pairs) == 3
    for mt in r.pairs:                       # YES and NO of one question on each venue; never "A wins" against "B wins"
        assert len({l.market for l in mt.legs if l.venue == "kalshi"}) == 1
        assert len({l.market for l in mt.legs if l.venue == "pm"}) == 1
    tot = r.pairs[0]
    assert {l.market for l in tot.legs} == {"atc-epl-tot-ful-2026-12-03-tot", "KXEPLGAME-26DEC03XXXYYY-TOT"}
    assert {l.market for l in r.pairs[2].legs} == {"atc-epl-tot-ful-2026-12-03-draw", "KXEPLGAME-26DEC03XXXYYY-TIE"}


# ---- each gate
def test_unknown_sport_on_either_side_never_matches():
    good_k = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")])
    good_p = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    unk_k = kalshi_event("KXMYSTERYGAME", [("WAS", "Washington Wizards"), ("MIA", "Miami Heat")], sport_key=None)
    unk_p = pm_moneyline("zzz", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    for kev, pev in ((unk_k, good_p), (good_k, unk_p), (unk_k, unk_p)):       # includes unknown vs unknown
        r = run(kev, pev)
        assert r.status == "rejected" and r.checks[-1].name == "sport" and "unknown" in r.checks[-1].detail


def test_venue_metadata_that_contradicts_the_league_map_is_rejected():
    kev = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], sport_key="cricket_team")
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    assert run(kev, pev).status == "rejected"


def test_same_sport_different_league_is_rejected():
    kev = kalshi_event("KXEUROLEAGUEGAME", [("RMA", "Real Madrid"), ("FCB", "FC Barcelona")])
    pev = pm_moneyline("bbl", ("Real Madrid", "rma"), ("FC Barcelona", "fcb"))
    r = run(kev, pev)
    assert r.status == "rejected" and r.checks[-1].name == "league"


def test_start_time_beyond_tolerance_is_rejected():
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    late = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], start=T0 + timedelta(hours=24))
    r = run(late, pev)
    assert r.status == "rejected" and r.checks[-1].name == "start_time"
    near = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], start=T0 + timedelta(hours=2))
    assert run(near, pev).status == "verified"
    assert run(near, pev, tol=1.0).status == "rejected"            # the tolerance is configurable


def test_kalshi_start_is_read_from_rule_text_when_given():
    ev = kalshi_event("KXEUROLEAGUEGAME", [("VAL", "Valencia Basket"), ("EFS", "Anadolu Efes SK")])
    for m in ev["markets"]:
        m["rules_primary"] = "If Valencia Basket wins the game originally scheduled for Dec 3, 2026 at 12:30 PM EST, then Yes."
    g = M.kalshi_game(ev)
    assert g.start_exact and g.start == datetime(2026, 12, 3, 17, 30, tzinfo=timezone.utc)


def test_teams_must_both_match_and_city_alone_is_not_enough():
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    other = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("ORL", "Orlando")])
    r = run(other, pev)
    assert r.status == "rejected" and r.checks[-1].name == "teams"
    assert M.team_match("nba", ("Washington Capitals",), "Washington") is None       # wrong sport's "Washington"
    assert M.team_match("nba", ("Los Angeles Lakers",), "Los Angeles C") is None
    assert M.team_match("nba", ("Los Angeles Lakers",), "Los Angeles L") == "alias"
    assert M.team_match("ncaamb", ("Arizona State",), "Arizona St.") == "exact"
    assert M.team_match("ncaamb", ("Arizona",), "Arizona St.") == "partial"          # shared words only: review, never live
    assert M.team_match("epl", ("Manchester United FC",), "Manchester City") is None
    assert M.team_match("laliga", ("Real Sociedad",), "Real Madrid") is None


def test_partial_team_match_is_review_only():
    kev = kalshi_event("KXNCAAMBGAME", [("NICH", "Nicholls St."), ("UTRGV", "UT Rio Grande Valley")])
    pev = pm_moneyline("cbb", ("UT Rio Grande Valley", "utrgv"), ("Nicholls", "nich"))
    r = run(kev, pev)
    assert r.status == "review" and r.pairs and "teams" in r.reason


def test_settlement_rules_must_agree():
    kev = kalshi_event("KXEPLGAME", [("TOT", "Tottenham"), ("FUL", "Fulham")], sport_key="soccer_team", rules=K_SOCCER, tie=True)
    advance = PM_SOCCER.replace("at the end of 90 minutes plus stoppage time", "of the tie. Overtime is included if played") \
                       .replace("following 90 minutes plus stoppage time", "")
    r = run(kev, pm_soccer("epl", ("Tottenham Hotspur FC", "tot"), ("Fulham FC", "ful"), rules=advance))
    assert r.status == "rejected" and r.checks[-1].name == "settlement" and "scope" in r.checks[-1].detail
    weeks = PM_BASKET.replace("two days", "two weeks")
    kb = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")])
    r2 = run(kb, pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"), rules=weeks))
    assert r2.status == "rejected" and "reschedule" in r2.checks[-1].detail
    r3 = run(kb, pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"), rules="Settles to the winner."))
    assert r3.status == "review" and "settlement" in r3.reason        # unreadable rules: paper only


def test_two_way_market_in_a_sport_with_draws_is_not_complementary():
    kev = kalshi_event("KXNFLGAME", [("DAL", "Dallas"), ("NYG", "New York G")], sport_key="football_team")
    pev = pm_moneyline("nfl", ("Dallas", "dal"), ("New York G", "nyg"), sport="football")
    r = run(kev, pev, ["Football"])
    assert r.status == "rejected" and r.checks[-1].name in ("settlement", "complementary")


def test_terms_parser_reads_both_venues():
    k = M.parse_terms(" ".join(K_SOCCER), "soccer"); p = M.parse_terms(PM_SOCCER, "soccer")
    assert k == p == M.Terms("regulation", "separate_market", 48, "fair_price", "not_stated")
    assert M.parse_terms(PM_BASKET, "basketball").resched_hours == 48
    nhl = "Overtime and any shootout are included if played. Rescheduled not within 48 hours: last fair market price."
    assert M.parse_terms(nhl, "hockey") == M.Terms("full_game", "not_stated", 48, "fair_price", "not_stated")
    t = M.parse_terms("If a player retires, the market will settle to the official winner. Rescheduled not within two weeks.", "tennis")
    assert t.retirement == "official_winner" and t.resched_hours == 336


# ---- NFL and college football
K_NFL = ("If {t} wins the {a} vs {b} Pro Football game originally scheduled for Dec 3, 2026, then the market resolves to Yes.",
         "The following market refers to the team who wins the game. If the game ends in a tie, the market will resolve to $0.50 "
         "for each team. If the game is postponed but begins within 48 hours from its originally scheduled start time, the "
         "market will remain open and resolve based on the official final result. If the game is not started within 48 hours, "
         "the market will resolve to a fair price.")
PM_NFL = ("This market will settle to the winner of the game. Overtime is included if played. If the game ends in a tie, "
          "the market will settle to $0.50. If the game is delayed, postponed, suspended or otherwise rescheduled to a date and "
          "time not within 48 hours of the originally scheduled date and time, the market will settle to the last fair market price.")
K_CFB = ("If {t} wins the {a} vs {b} college football game originally scheduled for Dec 4, 2026, then the market resolves to Yes.",
         "If the game is postponed but begins within 48 hours of its originally scheduled start time, the market will remain open "
         "and resolve based on the official final result. If the game is cancelled or not started within 48 hours of its "
         "originally scheduled start, the market will resolve to a fair price.")
PM_CFB = ("This market will settle to the winner of the college football game. Overtime is included if played. If the game is "
          "delayed, postponed, suspended or otherwise rescheduled to a date and time not within 48 hours of the originally "
          "scheduled date and time, the market will settle to the last fair market price.")


def nfl(pm_rules=PM_NFL, k_rules=K_NFL):
    kev = kalshi_event("KXNFLGAME", [("LAR", "Los Angeles R"), ("KC", "Kansas City")], sport_key="football_team",
                       rules=k_rules, code="26DEC03KCLAR")
    pev = pm_moneyline("nfl", ("Kansas City Chiefs", "kc"), ("Los Angeles Rams", "lar"), sport="football", rules=pm_rules)
    return run(kev, pev, ["Football"])


def test_nfl_moneyline_tie_is_an_unhedged_risk():
    r = nfl()
    assert r.status == "review", r.reason
    assert r.pairs, "the legs stay visible so a human can review them"
    tie = next(c for c in r.checks if c.name == "tie_risk")
    assert tie.ok is None and "unhedged" in tie.detail.lower()
    assert "guaranteed" in tie.detail.lower()
    assert all(c.ok is not False for c in r.checks)
    legs = {(l.venue, l.market, l.side): l.pays_on for l in r.pairs[0].legs}
    assert legs[("kalshi", "KXNFLGAME-26DEC03KCLAR-KC", "yes")] == "A"            # Chiefs are the Polymarket YES side
    assert legs[("kalshi", "KXNFLGAME-26DEC03KCLAR-LAR", "yes")] == "B"
    assert M.team_match("nfl", ("Los Angeles Rams",), "Los Angeles C") is None
    assert M.team_match("nfl", ("New York Jets",), "New York G") is None


def test_same_city_names_never_match_across_sports():
    """Boston/Chicago on the NHL card is not the NBA game, even when the names and the clock agree."""
    kev = kalshi_event("KXNHLGAME", [("BOS", "Boston"), ("CHI", "Chicago")], sport_key="hockey_team",
                       code="26DEC03BOSCHI")
    pev = pm_moneyline("nba", ("Boston Celtics", "bos"), ("Chicago Bulls", "chi"))
    r = run(kev, pev, ["Hockey"])
    assert r.status == "rejected" and r.pairs == []
    assert r.checks[-1].name == "sport"
    assert "hockey" in r.checks[-1].detail and "basketball" in r.checks[-1].detail
    # the names would be tempting inside one league table; that is not permission to cross sports
    assert M.team_match("nba", ("Boston Celtics",), "Boston") == "alias"
    assert M.team_match("nhl", ("Boston Bruins",), "Boston") == "alias"
    assert M.team_match("nhl", ("Boston Celtics",), "Boston") is None


def test_same_teams_on_a_different_event_date_are_rejected():
    kev = kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], code="26DEC10WASMIA")
    pev = pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"))
    r = run(kev, pev, ["Basketball"])
    assert r.status == "rejected" and r.pairs == []
    assert r.checks[-1].name == "event_date"
    assert "2026-12-10" in r.checks[-1].detail and "2026-12-03" in r.checks[-1].detail
    assert M.game_event_date(M.kalshi_game(kev)).isoformat() == "2026-12-10"
    assert M.slug_event_date(pev["slug"]).isoformat() == "2026-12-03"


def test_nfl_pair_rejected_when_tie_rules_differ():
    no_half = PM_NFL.replace("If the game ends in a tie, the market will settle to $0.50. ", "")
    assert nfl(pm_rules=no_half).status == "rejected"                            # tie not stated on Polymarket
    resolves_no = K_NFL[1].replace("the market will resolve to $0.50 for each team", 'the market called "Tie" resolves to Yes')
    assert nfl(k_rules=(K_NFL[0], resolves_no)).status == "rejected"


def test_cfb_state_abbreviation_matches_full_name():
    kev = kalshi_event("KXNCAAFGAME", [("LIB", "Liberty"), ("JVST", "Jacksonville St.")], sport_key="football_team", rules=K_CFB)
    pev = pm_moneyline("cfb", ("Jacksonville State", "jaxst"), ("Liberty", "librty"), sport="football", rules=PM_CFB)
    r = run(kev, pev, ["Football"])
    assert r.status == "verified", r.reason
    assert M.team_match("ncaaf", ("University of Texas",), "Texas") == "alias"
    assert M.team_match("ncaaf", ("Mont. State",), "Montana St.") == "alias"
    assert M.team_match("ncaaf", ("Texas Tech",), "Texas") is None or M.team_match("ncaaf", ("Texas Tech",), "Texas") == "partial"


# ---- men's sports only
def test_womens_games_are_never_matched():
    kev = kalshi_event("KXNCAAMBGAME", [("FAIR", "Fairfield"), ("LEH", "Lehigh")])
    pev = pm_moneyline("cbb", ("Fairfield (W)", "fair"), ("Lehigh (W)", "lehi"))
    r = run(kev, pev)
    assert r.status == "rejected" and r.checks[-1].name in ("mens_only", "teams")
    assert M.norm("Fairfield (W)") != M.norm("Fairfield")             # women's never normalizes to the men's team
    wk = kalshi_event("KXNCAAWBGAME", [("FAIR", "Fairfield"), ("LEH", "Lehigh")])
    wp = pm_moneyline("wcbb", ("Fairfield (W)", "fair"), ("Lehigh (W)", "lehi"))
    r2 = run(wk, wp)
    assert r2.status == "rejected" and r2.checks[-1].name == "mens_only"
    wn = kalshi_event("KXWNBAGAME", [("NY", "New York"), ("LV", "Las Vegas")])
    r3 = run(wn, pm_moneyline("wnba", ("New York Liberty", "ny"), ("Las Vegas Aces", "lv")))
    assert r3.status == "rejected" and r3.checks[-1].name == "mens_only"
