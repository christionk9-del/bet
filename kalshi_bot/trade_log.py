"""Trade log with profit and loss.

Every trade the bot makes (paper fills and real fills) is copied from data/arb.sqlite into a
CSV ledger that lives in the repo (scans/trades.csv), so it survives between runs, and is shown
as scans/trades.md with totals.

EV bets (kalshi_bot/ev_trader.py) are single Kalshi positions: they win n - cost or lose the
cost. Their "locked" column holds the expected profit at the sharp-book fair probability.

Settlement: an arb holds one side on each venue, so it pays $1.00 per contract whichever team
wins. Once the Kalshi leg's market is finalized as "yes" or "no", the trade's P&L is
contracts - cost (fees included in cost). Anything else (void, unknown) is flagged to check by
hand. Unwinds are already closed: their P&L is what the sell-back cost.

  python -m kalshi_bot trades            # update the ledger and print it
  python -m kalshi_bot trades --watch    # print each new trade as it happens
"""
import csv
import os
import sqlite3
import time
from datetime import datetime, timezone

COLUMNS = ["id", "time_utc", "mode", "game", "leg_a", "leg_b", "contracts", "cost", "locked_profit",
           "status", "kalshi_market", "closes_utc", "settled", "result", "pnl", "type", "side"]
# Rows that are trades (money in, or would be in paper). Paper counts only if the price was
# still there one second later, the same rule the paper report uses.
TRADE_SQL = ("SELECT id, ts, mode, pair, a_venue, a_market, a_side, a_limit, b_venue, b_market, b_side, b_limit, n, "
             "total_cost, profit, status, realized, closes, persisted_1s FROM opps WHERE "
             "(mode='paper' AND status='paper' AND persisted_1s=1 AND COALESCE(match_status,'verified')='verified') "
             "OR (mode='live' AND status IN ('filled','unwound','unwind_failed'))")


def _utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M") if ts else ""


def _key(mode, ts, a_market, b_market):
    return f"{mode}-{int(ts)}-{a_market}-{b_market}"


def from_db(db):
    """Trades in the sqlite log as ledger rows."""
    if not os.path.exists(db):
        return []
    con = sqlite3.connect(db)
    try:
        rows = con.execute(TRADE_SQL).fetchall()
    except sqlite3.OperationalError:          # no arb table, or an older one without the newer columns
        rows = []
    out = []
    for (_id, ts, mode, pair, av, am, aside, alim, bv, bm, bside, blim, n, cost, profit, status, realized,
         closes, _p) in rows:
        k_market = am if av == "kalshi" else (bm if bv == "kalshi" else "")
        r = {"id": _key(mode, ts, am, bm), "time_utc": _utc(ts), "mode": mode, "game": pair,
             "leg_a": f"{av} {am} {aside.upper()} @{alim:.3f}", "leg_b": f"{bv} {bm} {bside.upper()} @{blim:.3f}",
             "contracts": n, "cost": round(cost, 2), "locked_profit": round(profit, 2),
             "status": "paper fill" if status == "paper" else status, "kalshi_market": k_market,
             "closes_utc": _utc(closes), "settled": "", "result": "", "pnl": ""}
        if status == "unwound":
            r.update(settled="yes", result="unwound (closed early)", pnl=round(realized or 0, 2))
        elif status == "unwind_failed":
            r.update(result="ONE LEG STILL OPEN: close it by hand")
        r["type"] = "arb"
        out.append(r)
    try:
        ev_rows = con.execute("SELECT ts, mode, title, market, side, price, n, stake, fair, ev, status, result, pnl, grok "
                              "FROM ev_bets WHERE status IN ('paper','filled')").fetchall()
    except sqlite3.OperationalError:          # no EV bets table yet
        ev_rows = []
    for ts, mode, title, market, side, price, n, stake, fair, ev, status, result, pnl, grok in ev_rows:
        r = {"id": f"ev-{mode}-{int(ts)}-{market}", "time_utc": _utc(ts), "mode": mode, "game": title or market,
             "leg_a": f"kalshi {market} {side.upper()} @{price:.3f}", "leg_b": f"fair {fair:.1%}, EV {ev:+.0%}",
             "contracts": n, "cost": round(stake, 2), "locked_profit": round(n * fair - stake, 2),
             "status": "EV paper bet" if status == "paper" else "EV bet filled", "kalshi_market": market,
             "closes_utc": "", "settled": "", "result": "", "pnl": "", "type": "ev", "side": side}
        if pnl is not None:
            r.update(settled="yes", result=f"Kalshi {result}", pnl=round(pnl, 2))
        out.append(r)
    return out


def read(path):
    if not os.path.exists(path):
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def write(rows, path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def merge(old, new):
    """Add trades not yet in the ledger; never rewrite rows already there."""
    have = {r["id"] for r in old}
    return old + [r for r in new if r["id"] not in have]


def kalshi_result(session, ticker):
    """(finalized?, result) for a Kalshi market, from the public API."""
    from .arb import kalshi_get
    m = (kalshi_get(session, f"/markets/{ticker}") or {}).get("market") or {}
    return m.get("status") in ("finalized", "settled"), (m.get("result") or "")


def settle(rows, lookup=None, now=None):
    """Fill in P&L for trades whose Kalshi market has finalized. lookup(ticker) -> (done, result)."""
    if lookup is None:
        import requests
        s = requests.Session()
        lookup = lambda t: kalshi_result(s, t)             # noqa: E731
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    changed = 0
    for r in rows:
        if r.get("settled") == "yes" or r.get("status") == "unwind_failed" or not r.get("kalshi_market"):
            continue
        if r.get("closes_utc") and r["closes_utc"] > now:
            continue                                         # game not over yet
        try:
            done, result = lookup(r["kalshi_market"])
        except Exception:  # noqa: BLE001  network trouble: try again next run
            continue
        if not done:
            continue
        if result in ("yes", "no") and r.get("type") == "ev":
            won = result == r.get("side")
            pnl = float(r["contracts"]) - float(r["cost"]) if won else -float(r["cost"])
            r.update(settled="yes", result=f"Kalshi {result} ({'won' if won else 'lost'})", pnl=round(pnl, 2))
        elif result in ("yes", "no"):
            r.update(settled="yes", result=f"Kalshi {result}", pnl=round(float(r["contracts"]) - float(r["cost"]), 2))
        else:
            r.update(settled="check", result=f"Kalshi result '{result or 'none'}' (void?): check both venues by hand")
        changed += 1
    return changed


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def summary(rows):
    s = {}
    for mode in ("live", "paper"):
        rs = [r for r in rows if r["mode"] == mode]
        done = [r for r in rs if r.get("settled") == "yes"]
        openr = [r for r in rs if r.get("settled") != "yes"]
        s[mode] = {"trades": len(rs), "settled": len(done), "open": len(openr),
                   "staked": sum(_num(r["cost"]) for r in rs),
                   "realized": sum(_num(r["pnl"]) for r in done),
                   "wins": sum(_num(r["pnl"]) > 0 for r in done), "losses": sum(_num(r["pnl"]) < 0 for r in done),
                   "locked_open": sum(_num(r["locked_profit"]) for r in openr if r["status"] != "unwind_failed"),
                   "stuck": sum(r["status"] == "unwind_failed" for r in rs)}
    return s


def render(rows, generated=None):
    generated = generated or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    s = summary(rows)
    out = [f"# Trade log and P&L", "", f"Updated {generated}. Newest first. Paper trades are simulated: no money moved.", ""]
    out += ["| | Live (real money) | Paper (simulated) |", "|---|---|---|"]
    for label, key, fmt in [("Trades", "trades", "{:.0f}"), ("Settled", "settled", "{:.0f}"),
                            ("Open (game not settled)", "open", "{:.0f}"), ("Staked", "staked", "${:.2f}"),
                            ("**Realized P&L**", "realized", "**${:+.2f}**"), ("Wins / losses", None, None),
                            ("Locked (arb) / expected (EV) profit still open", "locked_open", "${:+.2f}"),
                            ("Stuck legs to close by hand", "stuck", "{:.0f}")]:
        if key is None:
            cells = [f"{s[m]['wins']} / {s[m]['losses']}" for m in ("live", "paper")]
        else:
            cells = [fmt.format(s[m][key]) for m in ("live", "paper")]
        out.append(f"| {label} | {cells[0]} | {cells[1]} |")
    days = {}
    for r in rows:
        if r.get("settled") == "yes":
            d = days.setdefault((r["time_utc"][:10], r["mode"]), [0, 0.0])
            d[0] += 1
            d[1] += _num(r["pnl"])
    if days:
        out += ["", "## P&L by day", "", "| day (UTC) | mode | settled trades | P&L |", "|---|---|---|---|"]
        out += [f"| {d} | {m} | {n} | ${p:+.2f} |" for (d, m), (n, p) in sorted(days.items(), reverse=True)]
    out += ["", "## Trades", ""]
    if not rows:
        out.append("No trades yet. The bot only trades when both sides of a verified match cost less than "
                   "$1.00 per pair after fees and slippage, which has been rare.")
    else:
        out += ["| time (UTC) | mode | game | leg A | leg B / EV | contracts | cost | locked or expected | status | result | P&L |",
                "|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in sorted(rows, key=lambda r: r["time_utc"], reverse=True)[:500]:
            pnl = f"${_num(r['pnl']):+.2f}" if r.get("pnl") not in ("", None) else "open"
            out.append(f"| {r['time_utc']} | {r['mode']} | {r['game']} | {r['leg_a']} | {r['leg_b']} | {r['contracts']} | "
                       f"${_num(r['cost']):.2f} | ${_num(r['locked_profit']):+.2f} | {r['status']} | {r.get('result', '')} | {pnl} |")
    out += ["", "EV bets are single bets: they can lose. Their expected profit uses the sharp-book fair probability.",
            "Locked profit is what the pair pays ($1.00 per contract) minus cost and fees. It becomes realized "
            "P&L when the game settles. A void or a settlement difference between venues can change it."]
    return "\n".join(out) + "\n"


def update(db="data/arb.sqlite", csv_path="scans/trades.csv", md_path="scans/trades.md", lookup=None):
    rows = merge(read(csv_path), from_db(db))
    settle(rows, lookup)
    write(rows, csv_path)
    with open(md_path, "w") as fh:
        fh.write(render(rows))
    return rows


def watch(db="data/arb.sqlite", every=2.0, out=print):
    """Print each trade (and each priced pair) as the bot logs it. Ctrl-C to stop."""
    last = 0
    if os.path.exists(db):
        last = sqlite3.connect(db).execute("SELECT COALESCE(MAX(id),0) FROM opps").fetchone()[0]
    out(f"Watching {db} for new trades. Ctrl-C to stop.")
    while True:
        if os.path.exists(db):
            con = sqlite3.connect(db)
            for (i, ts, mode, pair, av, am, aside, alim, bv, bm, bside, blim, n, cost, profit, status, realized) in con.execute(
                    "SELECT id, ts, mode, pair, a_venue, a_market, a_side, a_limit, b_venue, b_market, b_side, b_limit, n, "
                    "total_cost, profit, status, realized FROM opps WHERE id > ? ORDER BY id", (last,)):
                last = i
                pnl = f" realized ${realized:+.2f}" if realized else ""
                out(f"{_utc(ts)} [{mode} {status}] {pair}: {av} {aside.upper()} @{alim:.3f} + {bv} {bside.upper()} @{blim:.3f} "
                    f"x{n} cost ${cost:.2f} locked ${profit:+.2f}{pnl}")
            con.close()
        time.sleep(every)
