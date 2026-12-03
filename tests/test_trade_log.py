import sqlite3
import time

from kalshi_bot import trade_log
from kalshi_bot.arb import open_db


def _db(tmp_path, rows):
    path = str(tmp_path / "arb.sqlite")
    con = open_db(path)
    for r in rows:
        base = dict(ts=time.time() - 86400, mode="paper", pair="Bulls vs Knicks", kind="sports",
                    a_venue="kalshi", a_market="KXNBAGAME-X-CHI", a_side="yes", a_limit=0.46,
                    b_venue="pm", b_market="pm-slug", b_side="no", b_limit=0.50, n=10, total_cost=9.70,
                    profit=0.30, edge=0.03, depth_a=50, depth_b=50, persisted_1s=1, status="paper", detail="",
                    match_status="verified", realized=None, closes=time.time() - 3600)
        base.update(r)
        cols = ",".join(base)
        con.execute(f"INSERT INTO opps ({cols}) VALUES ({','.join('?' * len(base))})", tuple(base.values()))
    con.commit()
    return path


def test_only_trades_are_logged(tmp_path):
    db = _db(tmp_path, [{}, {"persisted_1s": 0}, {"status": "needs_review"}, {"status": "suspect"},
                        {"mode": "live", "status": "filled", "ts": time.time() - 5},
                        {"mode": "live", "status": "leg1_not_filled", "ts": time.time() - 9}])
    rows = trade_log.from_db(db)
    assert sorted((r["mode"], r["status"]) for r in rows) == [("live", "filled"), ("paper", "paper fill")]


def test_settle_and_pnl(tmp_path):
    db = _db(tmp_path, [{}, {"ts": time.time() - 100, "a_market": "KX-VOID", "b_market": "x"},
                        {"ts": time.time() - 50, "a_market": "KX-LATER", "b_market": "y", "closes": time.time() + 9e4}])
    results = {"KXNBAGAME-X-CHI": (True, "no"), "KX-VOID": (True, "")}
    rows = trade_log.update(db, str(tmp_path / "t.csv"), str(tmp_path / "t.md"), lookup=lambda t: results[t])
    by = {r["kalshi_market"]: r for r in rows}
    assert by["KXNBAGAME-X-CHI"]["settled"] == "yes" and by["KXNBAGAME-X-CHI"]["pnl"] == 0.30
    assert by["KX-VOID"]["settled"] == "check" and by["KX-VOID"]["pnl"] == ""
    assert by["KX-LATER"]["settled"] == ""                       # game not over: never looked up
    md = open(tmp_path / "t.md").read()
    assert "**$+0.30**" in md and "open" in md


def test_ledger_persists_and_does_not_duplicate(tmp_path):
    db = _db(tmp_path, [{}])
    csv_path, md = str(tmp_path / "t.csv"), str(tmp_path / "t.md")
    trade_log.update(db, csv_path, md, lookup=lambda t: (True, "yes"))
    rows = trade_log.update(db, csv_path, md, lookup=lambda t: (_ for _ in ()).throw(AssertionError("no relookup")))
    assert len(rows) == 1 and rows[0]["settled"] == "yes"
    # a fresh database (new CI run) keeps the old trades from the CSV
    rows = trade_log.update(str(tmp_path / "empty.sqlite"), csv_path, md)
    assert len(rows) == 1


def test_unwinds(tmp_path):
    db = _db(tmp_path, [{"mode": "live", "status": "unwound", "realized": -0.12},
                        {"mode": "live", "status": "unwind_failed", "ts": time.time() - 7}])
    rows = trade_log.update(db, str(tmp_path / "t.csv"), str(tmp_path / "t.md"), lookup=lambda t: (True, "yes"))
    s = trade_log.summary(rows)["live"]
    assert s["realized"] == -0.12 and s["stuck"] == 1 and s["losses"] == 1


def test_empty_render():
    assert "No trades yet" in trade_log.render([])
