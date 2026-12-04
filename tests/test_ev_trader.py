from datetime import datetime, timezone

import pytest

from kalshi_bot import ev_trader, trade_log
from kalshi_bot.ev_trader import Candidate, EVConfig, EVTrader, contracts_for, kalshi_fee_total, parse_grok, stake_for


def cand(price=0.40, fair=0.55, market="KXNBAGAME-26DEC05CHINYK-CHI"):
    return Candidate("KXNBAGAME-26DEC05CHINYK", market, "yes", "Chicago", price, fair)


def make(tmp_path, cands, grok=("BET", "EV: +30% | BET | stake"), book=0.40, live=False, kalshi=None, **cfg):
    c = EVConfig(kill_file=str(tmp_path / "KILL"), live=live, **cfg)
    t = EVTrader(c, db=str(tmp_path / "arb.sqlite"), kalshi=kalshi, grok=lambda text: grok, log=lambda m: None)
    t.candidates = lambda now=None: list(cands)
    t.live_price = lambda c: book
    t.settle = lambda: None
    return t


def bets(t):
    return t.db.execute("SELECT market, status, n, stake FROM ev_bets ORDER BY id").fetchall()


def test_ev_formula_matches_grok_system():
    c = cand(0.40, 0.55)
    assert c.cost == pytest.approx(0.4168)
    assert c.ev == pytest.approx(0.55 / 0.4168 - 1)          # EV = p x payout - 1, payout = 1/cost


def test_parse_grok():
    assert parse_grok("EV: +31% (range +12% to +50%) | BET | stake 1/3 Kelly") == ("BET", 31.0)
    assert parse_grok("EV: +31% (range -2% to +50%) | BET SMALLER | stake $1") == ("BET SMALLER", 31.0)
    assert parse_grok("EV: -5% (range -9% to 0%) | PASS | stake $0") == ("PASS", -5.0)
    assert parse_grok("I think it's fine") == (None, None)


def test_sizing_is_capped():
    cfg = EVConfig()
    s = stake_for(0.55, 0.4168, bankroll=1000, cfg=cfg, left_today=5)
    assert s == 1.0                                            # max stake $1
    assert stake_for(0.55, 0.4168, bankroll=1000, cfg=cfg, left_today=0.5) == 0.5
    n = contracts_for(1.0, 0.40)
    assert n * 0.40 + kalshi_fee_total(n, 0.40) <= 1.0 and n == 2


def test_paper_bet_logged_and_once_per_market(tmp_path):
    t = make(tmp_path, [cand()])
    assert t.scan_once() == 1
    assert t.scan_once() == 0                                  # never the same market twice
    assert [b[1] for b in bets(t)] == ["paper"]


def test_below_threshold_and_suspect(tmp_path):
    t = make(tmp_path, [cand(0.50, 0.55), cand(0.20, 0.55, market="KX-ODD")], book=None)
    t.live_price = lambda c: c.price
    t.scan_once()
    assert bets(t) == [("KX-ODD", "suspect", 0, 0.0)]          # 0.55/0.214 - 1 = +157%: not real


def test_price_moved_away(tmp_path):
    t = make(tmp_path, [cand()], book=0.47)                    # live ask now 47c: EV below 25%
    assert t.scan_once() == 0 and bets(t) == []


def test_grok_pass_and_smaller(tmp_path):
    t = make(tmp_path, [cand()], grok=("PASS", "EV: -3% | PASS"))
    assert t.scan_once() == 0 and bets(t)[0][1] == "grok_pass"
    (tmp_path / "b").mkdir()
    t = make(tmp_path / "b", [cand()], grok=("BET SMALLER", "x"), max_stake=4.0, paper_bankroll=1000)
    t.scan_once()
    full = contracts_for(4.0, 0.40)
    assert bets(t)[0][2] == contracts_for(2.0, 0.40) < full


def test_live_needs_flag_and_env(tmp_path, monkeypatch):
    monkeypatch.delenv("ARB_ENABLE_LIVE", raising=False)
    with pytest.raises(RuntimeError):
        make(tmp_path, [cand()], live=True)


class FakeKalshi:
    def __init__(self, fill=True):
        self.fill, self.orders = fill, []

    def balance_cents(self):
        return 5000

    def _req(self, method, path, json=None, **kw):
        self.orders.append(json)
        return {"order": {"status": "executed" if self.fill else "canceled", "fill_count": json["count"] if self.fill else 0}}


def test_live_requires_grok_and_obeys_kill(tmp_path, monkeypatch):
    monkeypatch.setenv("ARB_ENABLE_LIVE", "yes")
    k = FakeKalshi()
    t = make(tmp_path, [cand()], grok=(None, "no XAI_API_KEY"), live=True, kalshi=k)
    assert t.scan_once() == 0 and k.orders == [] and bets(t)[0][1] == "no_grok"
    (tmp_path / "KILL").write_text("stop")
    t = make(tmp_path, [cand(market="KX-2")], live=True, kalshi=k)
    assert t.scan_once() == 0 and k.orders == []


def test_live_fill_and_daily_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("ARB_ENABLE_LIVE", "yes")
    k = FakeKalshi()
    cs = [cand(market=f"KX-{i}") for i in range(10)]
    t = make(tmp_path, cs, live=True, kalshi=k, max_stake=1.0, daily_cap=2.0)
    t.scan_once()
    filled = [b for b in bets(t) if b[1] == "filled"]
    assert len(filled) == 2 and sum(b[3] for b in filled) <= 2.0
    assert all(o["action"] == "buy" and o["time_in_force"] == "fill_or_kill" for o in k.orders)


def test_daily_loss_limit(tmp_path, monkeypatch):
    t = make(tmp_path, [cand(market="KX-NEW")], daily_loss_limit=1.0)
    t.db.execute("INSERT INTO ev_bets (ts, mode, market, side, status, stake, pnl) VALUES (?, 'paper', 'KX-OLD', 'yes', 'paper', 1.2, -1.2)",
                 (datetime.now(timezone.utc).timestamp(),))
    assert t.scan_once() == 0


def test_ev_bets_in_trade_log(tmp_path):
    t = make(tmp_path, [cand(), cand(market="KX-LOSE")])
    t.scan_once()
    db = str(tmp_path / "arb.sqlite")
    rows = trade_log.update(db, str(tmp_path / "t.csv"), str(tmp_path / "t.md"),
                            lookup=lambda m: (True, "no" if m == "KX-LOSE" else "yes"))
    by = {r["kalshi_market"]: r for r in rows}
    win, lose = by["KXNBAGAME-26DEC05CHINYK-CHI"], by["KX-LOSE"]
    assert win["type"] == "ev" and win["pnl"] == round(win["contracts"] - win["cost"], 2) > 0
    assert lose["pnl"] == -lose["cost"]


def test_series_for_mens_defaults():
    s = ev_trader.series_for(EVConfig.from_env().leagues)
    assert "KXNBAGAME" in s and "KXNCAAMBSPREAD" in s and not any("WB" in x or "WNBA" in x for x in s)
