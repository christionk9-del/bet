"""Live-safety tests. No test here talks to a real venue: orders go to fakes."""
from datetime import datetime, timedelta, timezone

import pytest

from kalshi_bot import arb


def make_bot(tmp_path, monkeypatch, live=True, **cfg):
    if live:
        monkeypatch.setenv(arb.LIVE_ENV, "yes")
    monkeypatch.delenv(arb.KILL_ENV, raising=False)
    c = arb.ArbConfig(live=live, min_profit=0.0, kill_file=str(tmp_path / "KILL"), leg_timeout_s=0.0, **cfg)
    bot = arb.ArbBot(c, db=str(tmp_path / "arb.sqlite"), kalshi=object(), pm=object())
    monkeypatch.setattr(arb.time, "sleep", lambda s: None)
    monkeypatch.setattr(bot, "funds_ok", lambda opp: (True, ""))
    return bot


def make_pair(status="verified"):
    inst = [arb.Instrument("kalshi", "K-A", "yes", "A"), arb.Instrument("pm", "p-a", "no", "B")]
    return arb.Pair("Test game", "sports", inst, datetime.now(timezone.utc) + timedelta(hours=5), "", status,
                    [("teams", None if status != "verified" else True, "partial name match")])


BOOKS = {("kalshi", "K-A"): {"yes": [arb.Level(0.46, 5)], "no": []}, ("pm", "p-a"): {"yes": [], "no": [arb.Level(0.50, 50)]}}


def orders_recorder(bot, monkeypatch, fills):
    """fills: function (venue, action, n, price) -> filled quantity."""
    sent = []
    def place(inst, n, price, action="buy", tif=None):
        if bot.killed():
            return 0.0
        sent.append((inst.venue, action, n, round(price, 2), tif))
        return float(fills(inst.venue, action, n, price))
    monkeypatch.setattr(bot, "_place", place)
    monkeypatch.setattr(bot, "books", lambda pair: BOOKS)
    return sent


def statuses(bot):
    return [r[0] for r in bot.db.execute("SELECT status FROM opps ORDER BY id")]


# ---- paper is the default; live needs the flag AND the env var
def test_paper_is_the_default_and_live_needs_flag_and_env(tmp_path, monkeypatch):
    assert arb.ArbConfig().live is False and arb.ArbConfig.from_env().live is False
    monkeypatch.delenv(arb.LIVE_ENV, raising=False)
    with pytest.raises(RuntimeError):
        arb.ArbBot(arb.ArbConfig(live=True), db=str(tmp_path / "a.sqlite"), pm=object())
    monkeypatch.setenv(arb.LIVE_ENV, "yes")          # the env var alone does not make it live
    assert arb.ArbBot(arb.ArbConfig(), db=str(tmp_path / "b.sqlite"), pm=object()).mode == "paper"
    assert arb.ArbBot(arb.ArbConfig(live=True), db=str(tmp_path / "c.sqlite"), pm=object()).mode == "live"


def test_cli_live_flag_without_env_sends_nothing(monkeypatch, tmp_path):
    from kalshi_bot import __main__ as cli
    monkeypatch.delenv(arb.LIVE_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["kalshi_bot", "arb", "--live", "--minutes", "0.001"])
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert arb.LIVE_ENV in str(e.value)


def test_paper_mode_never_places_orders(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, live=False)
    sent = orders_recorder(bot, monkeypatch, lambda *a: 99)
    bot.scan_once([make_pair()], log=lambda m: None)
    assert sent == [] and statuses(bot) == ["paper"]


# ---- loose matches stay paper-only
def test_review_pairs_are_never_traded_even_in_live_mode(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch)
    sent = orders_recorder(bot, monkeypatch, lambda *a: 99)
    logs = []
    bot.scan_once([make_pair("review")], log=logs.append)
    assert sent == [] and statuses(bot) == ["needs_review"]
    assert any("[needs-review]" in m for m in logs)


# ---- execution
def test_both_legs_fill(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch)
    sent = orders_recorder(bot, monkeypatch, lambda venue, action, n, px: n)
    bot.scan_once([make_pair()], log=lambda m: None)
    assert statuses(bot) == ["filled"] and [s[1] for s in sent] == ["buy", "buy"]
    assert sent[0][0] == "kalshi" and sent[0][2] == sent[1][2] == 5         # thinner book first, equal contracts


def test_second_leg_missing_unwinds_and_verifies(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch)
    sent = orders_recorder(bot, monkeypatch, lambda venue, action, n, px: n if venue == "kalshi" else 0)
    bot.scan_once([make_pair()], log=lambda m: None)
    row = bot.db.execute("SELECT status, detail, realized FROM opps").fetchone()
    assert row[0] == "unwound" and "verified" in row[1] and row[2] < 0
    assert ("kalshi", "sell", 5, 0.43, "immediate_or_cancel") in sent
    assert not bot.killed()


def test_unwind_that_does_not_fill_trips_the_kill_switch(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, unwind_attempts=3)
    def fills(venue, action, n, px):
        return n if (venue, action) == ("kalshi", "buy") else (2 if action == "sell" and px > 0.42 else 0)
    sent = orders_recorder(bot, monkeypatch, fills)
    logs = []
    bot.scan_once([make_pair()], log=logs.append)
    row = bot.db.execute("SELECT status, detail FROM opps").fetchone()
    assert row[0] == "unwind_failed" and "STILL OPEN" in row[1]
    assert bot.killed() and any("[KILL]" in m for m in logs)
    assert [s[3] for s in sent if s[1] == "sell"] == [0.43, 0.40, 0.37]      # each try at a lower price
    before = len(sent)
    bot._seen.clear(); bot._last_scan.clear()
    bot.scan_once([make_pair()], log=lambda m: None)                          # kill switch: nothing more goes out
    assert len(sent) == before and statuses(bot)[-1] == "killed"


def test_kill_switch_file_and_env_stop_the_bot(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch)
    (tmp_path / "KILL").write_text("stop")
    logs = []
    bot.run(minutes=0.01, log=logs.append)
    assert any("[KILL]" in m for m in logs) and not any("[match]" in m for m in logs)
    (tmp_path / "KILL").unlink()
    monkeypatch.setenv(arb.KILL_ENV, "1")
    assert bot.killed()


# ---- limits
def test_daily_loss_limit_blocks_new_trades(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, daily_loss_limit=0.10)
    sent = orders_recorder(bot, monkeypatch, lambda venue, action, n, px: n if venue == "kalshi" else 0)
    bot.scan_once([make_pair()], log=lambda m: None)          # unwinds at a loss of 5 x 3c = 15c
    assert bot.loss_today() >= 0.10
    n = len(sent); bot._seen.clear(); bot._last_scan.clear()
    bot.scan_once([make_pair()], log=lambda m: None)
    assert len(sent) == n and statuses(bot) == ["unwound", "loss_limit"]


def test_open_exposure_and_stake_caps(tmp_path, monkeypatch):
    bot = make_bot(tmp_path, monkeypatch, max_open_exposure=6.0)
    sent = orders_recorder(bot, monkeypatch, lambda venue, action, n, px: n)
    bot.scan_once([make_pair()], log=lambda m: None)          # about $4.90 of open exposure
    bot._seen.clear(); bot._last_scan.clear()
    bot.scan_once([make_pair()], log=lambda m: None)
    assert statuses(bot) == ["filled", "exposure_cap"] and len(sent) == 2
    (tmp_path / "x").mkdir()
    small = make_bot(tmp_path / "x", monkeypatch, max_cost=2.0)
    orders_recorder(small, monkeypatch, lambda venue, action, n, px: n)
    monkeypatch.setattr(small, "books", lambda pair: {("kalshi", "K-A"): {"yes": [arb.Level(0.42, 50)], "no": []},
                                                      ("pm", "p-a"): {"yes": [], "no": [arb.Level(0.50, 50)]}})
    small.scan_once([make_pair()], log=lambda m: None)
    n, cost = small.db.execute("SELECT n, total_cost FROM opps").fetchone()
    assert n == 2 and cost <= 2.0                                             # max stake per arb


# ---- keys
def test_keys_come_from_env_and_are_not_kept_or_printed(monkeypatch, capsys):
    import base64
    secret = base64.b64encode(b"k" * 32).decode()
    monkeypatch.setenv("POLYMARKET_KEY_ID", "key-id-123"); monkeypatch.setenv("POLYMARKET_SECRET_KEY", secret)
    pm = arb.PolyClient()
    assert pm.authed
    assert secret not in repr(vars(pm)) and secret not in repr(pm)
    h = pm._headers("GET", "/v1/account/balances")
    assert secret not in repr(h)
    assert secret not in capsys.readouterr().out


# ---- forward-test harness
class FakePM:
    def __init__(self, events):
        self._events = events
    def events(self, **params):
        return self._events if not params.get("offset") else []


def test_game_pairs_audit_and_paper_report(tmp_path, monkeypatch):
    from tests.test_matcher import kalshi_event, pm_moneyline
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=6)
    kalshi = {"KXNBAGAME": [kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], start=start)],
              "KXNBLGAME": [kalshi_event("KXNBLGAME", [("BH", "Brisbane Heat"), ("PS", "Perth Scorchers")], start=start)]}
    def fake_get(session, path, params=None, min_interval=0):
        if path == "/events":
            return {"events": kalshi.get(params["series_ticker"], [])}
        return {"series": {"tags": ["Basketball"]}}
    monkeypatch.setattr(arb, "kalshi_get", fake_get)
    pm = FakePM([pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"), start=start),
                 pm_moneyline("nbl", ("Brisbane Bullets", "bri"), ("Perth Wildcats", "per"), start=start),
                 pm_moneyline("utr", ("Hahn, Jonas", "hah"), ("Staley, Jera", "sta"), start=start, sport="tennis")])
    cfg = arb.ArbConfig(kill_file=str(tmp_path / "KILL"), leagues=())        # every mapped league
    pairs, audit = arb.game_pairs(pm, None, cfg, cache={})
    assert [p.status for p in pairs] == ["verified"] and "WAS" in pairs[0].instruments[2].market
    by_pm = {r.pm_id: r for r in audit}
    assert by_pm["nba-was-mia-2026-12-03"].status == "verified"
    assert by_pm["nbl-bri-per-2026-12-03"].status == "rejected" and "teams" in by_pm["nbl-bri-per-2026-12-03"].reason
    assert by_pm["utr-hah-sta-2026-12-03"].status == "rejected" and "unknown" in by_pm["utr-hah-sta-2026-12-03"].reason

    bot = arb.ArbBot(cfg, db=str(tmp_path / "arb.sqlite"), pm=pm, audit=True)
    logs = []
    bot.log_audit(audit, logs.append); bot.log_audit(audit, logs.append)      # second call adds nothing
    assert len(logs) == 3 and all(m.startswith("[candidate]") for m in logs)
    monkeypatch.setattr(arb.time, "sleep", lambda s: None)
    monkeypatch.setattr(bot, "books", lambda pair: {(i.venue, i.market): {"yes": [arb.Level(0.46, 5)], "no": [arb.Level(0.50, 50)]}
                                                    for i in pair.instruments})
    bot.scan_once(pairs, log=lambda m: None)
    out = []
    rep = arb.paper_report(str(tmp_path / "arb.sqlite"), out.append)
    assert rep["games"] == 3 and rep["by_status"] == {"verified": 1, "rejected": 2}
    assert rep["rejected_by_check"] == {"teams": 1, "sport": 1}
    assert rep["verified_locks"] == 1 and rep["locks_held"] == 1 and rep["est_pnl"] > 0
    assert any("verified locks seen: 1" in line for line in out)


def test_default_scan_covers_only_nfl_cfb_nba_cbb(tmp_path, monkeypatch):
    from tests.test_matcher import kalshi_event, pm_moneyline
    assert arb.ArbConfig().leagues == ("nfl", "ncaaf", "nba", "ncaamb")
    monkeypatch.setenv("ARB_LEAGUES", "nba, nfl")
    assert arb.ArbConfig.from_env().leagues == ("nba", "nfl")
    start = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=6)
    kalshi = {"KXNBAGAME": [kalshi_event("KXNBAGAME", [("WAS", "Washington"), ("MIA", "Miami")], start=start)],
              "KXEUROLEAGUEGAME": [kalshi_event("KXEUROLEAGUEGAME", [("RMA", "Real Madrid"), ("FCB", "FC Barcelona")], start=start)]}
    def fake_get(session, path, params=None, min_interval=0):
        if path == "/events":
            return {"events": kalshi.get(params["series_ticker"], [])}
        return {"series": {"tags": ["Basketball"]}}
    monkeypatch.setattr(arb, "kalshi_get", fake_get)
    pm = FakePM([pm_moneyline("nba", ("Washington Wizards", "was"), ("Miami Heat", "mia"), start=start),
                 pm_moneyline("eurolg", ("Real Madrid", "rma"), ("FC Barcelona", "fcb"), start=start),
                 pm_moneyline("wcbb", ("Fairfield (W)", "fair"), ("Lehigh (W)", "lehi"), start=start)])
    pairs, audit = arb.game_pairs(pm, None, arb.ArbConfig(), cache={})
    assert [r.pm_id for r in audit] == ["nba-was-mia-2026-12-03"] and len(pairs) == 1


def test_womens_leagues_are_dropped_from_the_scan_list(monkeypatch):
    monkeypatch.setenv("ARB_LEAGUES", "nba,wnba,ncaawb,ncaamb")
    assert arb.ArbConfig.from_env().leagues == ("nba", "ncaamb")
    assert arb.ArbConfig().mens_only is True
