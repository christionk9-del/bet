"""CLI.  python -m kalshi_bot setup | paper-run | paper-report | arb | ...  (run with -h for all)"""
import argparse
import json
import os
import sys

from . import envfile

envfile.load()           # settings and keys from .env (never overrides the shell); must run before config is read

from . import calibration  # noqa: E402
from .config import CONFIG  # noqa: E402


def cmd_calibrate(a):
    from .client import KalshiClient
    obs = calibration.collect(KalshiClient(), max_events=a.max_events)
    table = calibration.summarize(obs)
    calibration.save(table)
    print(calibration.report(table))
    print(f"\nSaved to {CONFIG.calibration_path}. A '$ back per $1' above ~1.05 in a "
          f"well-sampled bucket is the ONLY thing that justifies live betting.")


def _scan():
    from .client import KalshiClient
    from .strategy import find_candidates
    table = calibration.load()
    if not table:
        sys.exit("No calibration table. Run `python -m kalshi_bot calibrate` first.")
    return find_candidates(KalshiClient().events(status="open"), table)


def cmd_scan(a):
    cands = _scan()
    if not cands:
        print("No positive-edge tail bets right now. (That is the expected, honest answer most days.)")
    for c in cands[:20]:
        print(f"{c.ticker:40} {c.side:3} @{c.price_c:>2}c x{c.count:<3} est win {c.est_win_prob:6.2%} "
              f"breakeven {c.breakeven:6.2%} edge {c.edge_c:+.2f}c/contract  closes {c.hours_to_close:.0f}h")


def cmd_trade(a):
    from .client import KalshiClient
    from .ledger import Ledger
    mode = "live" if a.live else "paper"
    led, client = Ledger(), KalshiClient()
    if a.live and not CONFIG.key_id:
        sys.exit("Live mode needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
    placed = 0
    for c in _scan():
        if led.has_event(c.event_ticker, mode):
            continue
        if c.cost_c > led.remaining_c(mode):
            continue
        if a.live:
            if client.balance_cents() < c.cost_c:
                print("Insufficient balance; stopping.")
                break
            resp = client.buy_limit(c.ticker, c.side, c.count, c.price_c)
            print("order:", json.dumps(resp.get("order", resp))[:200])
        led.record(c, mode)
        placed += 1
        print(f"[{mode}] BUY {c.side} {c.ticker} x{c.count} @{c.price_c}c (edge {c.edge_c:+.2f}c)")
    print(f"{placed} orders placed; ${led.remaining_c(mode)/100:.2f} budget left today.")


def cmd_settle(a):
    from .client import KalshiClient
    from .ledger import Ledger
    led, client = Ledger(), KalshiClient()
    for t in led.open_tickers():
        m = client._req("GET", f"/markets/{t}")["market"]
        if m.get("result") in ("yes", "no"):
            print(f"{t}: {m['result']} ({led.settle(t, m['result'])} orders)")


def cmd_stats(a):
    from .ledger import Ledger
    for mode in ("paper", "live"):
        print(mode, Ledger().stats(mode))


def cmd_simulate(a):
    from .simulate import simulate_week
    r = simulate_week(a.price, a.win_prob, a.bets)
    print(json.dumps(r, indent=2))


def cmd_combo(a):
    from . import combo
    legs, mult = a.legs, a.payout / a.cost
    lp = combo.per_leg_price(a.cost, a.payout, legs)
    print(f"Implied combo prob {combo.implied_prob(a.cost, a.payout):.3%} (1 in {mult:.0f}); "
          f"avg leg price {lp:.1%}")
    print("EV per $1 if every leg's true prob differs from its price by:")
    for e in (-0.05, -0.03, -0.01, 0.0, 0.01, 0.03):
        print(f"  {e*100:+.0f} pts/leg -> ${combo.uniform_edge_ev(legs, lp, e):.2f}")
    true_p = (lp + a.edge) ** legs
    print(f"\n${a.stake}/combo x {a.per_week}/week at {a.edge*100:+.0f} pts/leg edge:")
    r = combo.weekly_plan(a.stake, mult, true_p, a.per_week)
    for k, v in r.items():
        print(f"  {k:30} {v:,.3f}" if isinstance(v, float) else f"  {k:30} {v}")


def _sharp_lookup_fn():
    from . import ev_finder
    def fn(events):
        lines = []
        for sport in ev_finder.sports_in(events):
            lines += ev_finder.fetch_sharp(sport)
        return ev_finder.sharp_prob_lookup(events, lines)
    return fn


def cmd_ev_scan(a):
    from . import ev_finder
    from .client import KalshiClient
    from .ledger import Ledger
    events = list(KalshiClient().events(status="open"))
    lines = []
    for sport in ev_finder.sports_in(events):
        lines += ev_finder.fetch_sharp(sport)
    legs = ev_finder.find_ev_legs(events, lines, min_edge=a.min_edge)
    led = Ledger()
    print(f"{len(lines)} sharp lines, {len(legs)} +EV Kalshi legs (edge >= {a.min_edge:.0%} after fee)")
    for l in legs[:30]:
        led.log_ev(l)
        print(f"{l.side.upper():3} {l.market_ticker:45} ask {l.price_c:>2}c  fair {l.fair:6.1%}  edge {l.edge:+.1%}")


def cmd_ev_settle(a):
    from .client import KalshiClient
    from .ledger import Ledger
    led, client = Ledger(), KalshiClient()
    for t in led.open_ev():
        res = client.market(t).get("result")
        if res in ("yes", "no"):
            led.settle_ev(t, res)
    print(led.ev_report())


def cmd_combo_scan(a):
    from .client import KalshiClient
    from .combo_builder import plan_combos
    table = calibration.load()
    if not table and a.source != "sharp":
        sys.exit("No calibration table. Run `python -m kalshi_bot calibrate` first.")
    fn = _sharp_lookup_fn() if a.source == "sharp" else None
    plans = plan_combos(KalshiClient(), table or {}, prob_lookup_fn=fn)
    if not plans:
        print("No combo has enough underpriced legs right now.")
    for p in plans[:a.top]:
        print(json.dumps(p.summary(), indent=2))


def cmd_combo_trade(a):
    from .client import KalshiClient
    from .combo_builder import execute, plan_combos
    from .ledger import Ledger
    mode = "live" if a.live else ("quote-only" if a.quote_only else "paper")
    if mode != "paper" and not CONFIG.key_id:
        sys.exit(f"{mode} mode needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
    table = calibration.load()
    if not table and a.source != "sharp":
        sys.exit("No calibration table. Run `python -m kalshi_bot calibrate` first.")
    client, led = KalshiClient(), Ledger()
    fn = _sharp_lookup_fn() if a.source == "sharp" else None
    for plan in plan_combos(client, table or {}, prob_lookup_fn=fn)[:a.max_attempts]:
        if execute(plan, client, led, mode):
            break


def cmd_combo_settle(a):
    from .client import KalshiClient
    from .combo_builder import settle_paper
    from .ledger import Ledger
    client, led = KalshiClient(), Ledger()
    for cid, mode, ticker, legs in led.open_combos():
        if ticker:
            res = client.market(ticker).get("result")
            res = res if res in ("yes", "no") else None
        else:
            res = settle_paper(legs, client.market)
        if res:
            led.settle_combo(cid, res)
            print(f"combo {cid} ({mode}): {res}")
    for mode in ("paper", "live"):
        print(mode, led.combo_stats(mode))


def cmd_backtest(a):
    from . import backtest
    if a.download:
        backtest.download(a.data_dir)
    backtest.run(a.data_dir)


def cmd_pnl(a):
    from . import pnl
    pnl.ev_filter_report() if a.ev_only else pnl.run(stake=a.stake)


def cmd_updown_backtest(a):
    from . import updown
    updown.run_backtest(a.series, a.product)


def cmd_forward(a):
    from . import forward
    forward.run(hours=a.hours)


def cmd_forward_report(a):
    from . import forward
    forward.report()


def cmd_speedbot(a):
    import asyncio
    from .speedbot import SpeedBot, SpeedConfig
    if a.live and not CONFIG.key_id:
        sys.exit("Live mode needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
    cfg = SpeedConfig(min_edge=a.edge, stake=a.stake, live=a.live)
    try:
        asyncio.run(SpeedBot(cfg).run(book_mode=a.book, minutes=a.minutes))
    except (TimeoutError, asyncio.TimeoutError):
        print(f"[stop] ran for {a.minutes} minutes")
    except KeyboardInterrupt:
        print("[stop] interrupted")


def cmd_speedbot_report(a):
    from .speedbot import report
    report()


def cmd_arb(a, audit=False):
    from .arb import ArbBot, ArbConfig, PolyClient, LIVE_ENV, live_enabled
    live = bool(getattr(a, "live", False))
    cfg = ArbConfig.from_env(live=live, min_edge=a.min_edge, max_contracts=a.max_contracts, max_cost=a.max_cost,
                             crypto=a.crypto, sports=not a.no_sports, events=not a.no_events,
                             include_live_games=a.live_games)
    kalshi = None
    if live:
        if not live_enabled():
            sys.exit(f"Live trading needs both --live and {LIVE_ENV}=yes in the environment. Nothing was sent.")
        from .client import KalshiClient
        pm = PolyClient()
        if not (CONFIG.key_id and pm.authed):
            sys.exit("Live arb needs KALSHI_KEY_ID/KALSHI_PRIVATE_KEY_PATH and POLYMARKET_KEY_ID/POLYMARKET_SECRET_KEY.")
        kalshi = KalshiClient()
    try:
        ArbBot(cfg, kalshi=kalshi, audit=audit).run(minutes=a.minutes)
    except KeyboardInterrupt:
        print("[stop]")


def cmd_setup(a):
    from . import setup_wizard
    sys.exit(setup_wizard.check() if a.check else setup_wizard.run())


def cmd_paper_run(a):
    a.live = False
    cmd_arb(a, audit=True)
    cmd_paper_report(a)


def cmd_paper_report(a):
    from .arb import paper_report
    paper_report()


def cmd_trades(a):
    from . import trade_log
    if a.watch:
        try:
            trade_log.watch(a.db)
        except KeyboardInterrupt:
            pass
        return
    trade_log.update(a.db, a.csv, a.md)
    with open(a.md) as fh:
        print(fh.read())


def cmd_ev_trade(a):
    from .arb import LIVE_ENV, live_enabled
    from .ev_trader import EVConfig, EVTrader
    live = bool(a.live)
    cfg = EVConfig.from_env(live=live, min_ev=a.min_ev, max_stake=a.max_stake, daily_cap=a.daily_cap)
    if not os.environ.get("ODDS_API_KEY"):
        sys.exit("ev-trade needs ODDS_API_KEY (free key at the-odds-api.com) for sharp-book fair odds.")
    kalshi = None
    if live:
        if not live_enabled():
            sys.exit(f"Live trading needs both --live and {LIVE_ENV}=yes in the environment. Nothing was sent.")
        if cfg.require_grok and not os.environ.get("XAI_API_KEY"):
            sys.exit("Live EV bets need Grok's check: set XAI_API_KEY (console.x.ai), or ARB_EV_REQUIRE_GROK=no.")
        from .client import KalshiClient
        if not CONFIG.key_id:
            sys.exit("Live EV bets need KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH.")
        kalshi = KalshiClient()
    try:
        EVTrader(cfg, kalshi=kalshi).run(every_minutes=a.every, minutes=a.minutes)
    except KeyboardInterrupt:
        print("[stop]")


def cmd_arb_report(a):
    from .arb import report
    report()


def cmd_oddsapi_arbs(a):
    from . import oddsapi_arbs
    oddsapi_arbs.run(a.sports.split(","), a.markets, a.regions, a.min, a.suspect, a.bankroll,
                     tuple(x for x in a.exclude.split(",") if x))


def main():
    p = argparse.ArgumentParser(prog="kalshi_bot")
    sp = p.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("calibrate"); c.add_argument("--max-events", type=int, default=3000); c.set_defaults(f=cmd_calibrate)
    sp.add_parser("scan").set_defaults(f=cmd_scan)
    t = sp.add_parser("trade"); t.add_argument("--live", action="store_true"); t.set_defaults(f=cmd_trade)
    sp.add_parser("settle").set_defaults(f=cmd_settle)
    sp.add_parser("stats").set_defaults(f=cmd_stats)
    s = sp.add_parser("simulate", help="odds of hitting 10x in a week")
    s.add_argument("--price", type=int, default=5); s.add_argument("--win-prob", type=float, default=0.045)
    s.add_argument("--bets", type=int, default=35); s.set_defaults(f=cmd_simulate)
    cb = sp.add_parser("combo", help="evaluate a parlay/combo and a weekly combo plan")
    cb.add_argument("--cost", type=float, default=9.86); cb.add_argument("--payout", type=float, default=1562.50)
    cb.add_argument("--legs", type=int, default=16); cb.add_argument("--edge", type=float, default=-0.02,
                    help="assumed true-minus-price per leg, e.g. -0.02")
    cb.add_argument("--stake", type=float, default=5.0); cb.add_argument("--per-week", type=int, default=7)
    cb.set_defaults(f=cmd_combo)
    cs = sp.add_parser("combo-scan"); cs.add_argument("--top", type=int, default=3)
    cs.add_argument("--source", choices=["calibration", "sharp"], default="sharp"); cs.set_defaults(f=cmd_combo_scan)
    ct = sp.add_parser("combo-trade")
    ct.add_argument("--live", action="store_true")
    ct.add_argument("--quote-only", action="store_true", help="request real quotes, never accept")
    ct.add_argument("--max-attempts", type=int, default=3)
    ct.add_argument("--source", choices=["calibration", "sharp"], default="sharp")
    ev = sp.add_parser("ev-scan", help="+EV Kalshi legs vs devigged sharp lines (logs them)")
    ev.add_argument("--min-edge", type=float, default=0.02); ev.set_defaults(f=cmd_ev_scan)
    sp.add_parser("ev-settle", help="settle logged +EV legs and report if they really won").set_defaults(f=cmd_ev_settle)
    ct.set_defaults(f=cmd_combo_trade)
    sp.add_parser("combo-settle").set_defaults(f=cmd_combo_settle)
    bt = sp.add_parser("backtest", help="backtest on the public Hugging Face Kalshi dataset")
    bt.add_argument("--download", action="store_true"); bt.add_argument("--data-dir", default="data/hf")
    bt.set_defaults(f=cmd_backtest)
    pl = sp.add_parser("pnl", help="P&L replay of the $5/day plan on real trades")
    oa = sp.add_parser("oddsapi-arbs", help="sportsbook arbs from The Odds API (needs ODDS_API_KEY)")
    oa.add_argument("--sports", default="basketball_nba,icehockey_nhl,americanfootball_nfl,americanfootball_ncaaf,basketball_ncaab")
    oa.add_argument("--markets", default="h2h,spreads,totals"); oa.add_argument("--regions", default="us,us2,us_ex")
    oa.add_argument("--min", type=float, default=0.3, help="minimum profit percent"); oa.add_argument("--suspect", type=float, default=8.0)
    oa.add_argument("--bankroll", type=float, default=100.0); oa.add_argument("--exclude", default="")
    oa.set_defaults(f=cmd_oddsapi_arbs)
    ar = sp.add_parser("arb", help="Kalshi <-> Polymarket US arbitrage (paper unless --live)")
    ar.add_argument("--live", action="store_true", help="send real orders; also needs ARB_ENABLE_LIVE=yes")
    pr = sp.add_parser("paper-run", help="paper forward test: logs every candidate and why it passed or failed")
    for x in (ar, pr):
        x.add_argument("--minutes", type=float)
        x.add_argument("--min-edge", type=float, default=None); x.add_argument("--max-contracts", type=int, default=None)
        x.add_argument("--max-cost", type=float, default=None, help="max stake per arb, dollars")
        x.add_argument("--crypto", action="store_true", help="also scan 15-minute crypto Up/Down")
        x.add_argument("--no-events", action="store_true", help="skip the politics/culture review-only candidate scan")
        x.add_argument("--no-sports", action="store_true"); x.add_argument("--live-games", action="store_true")
    ar.set_defaults(f=cmd_arb); pr.set_defaults(f=cmd_paper_run)
    sp.add_parser("paper-report", help="summary of the paper forward test").set_defaults(f=cmd_paper_report)
    su = sp.add_parser("setup", help="guided setup: keys, read-only key check, limits, .env, schedule")
    su.add_argument("--check", action="store_true", help="only re-check the keys in .env (read-only)")
    su.set_defaults(f=cmd_setup)
    sp.add_parser("arb-report").set_defaults(f=cmd_arb_report)
    et = sp.add_parser("ev-trade", help="auto-bet Kalshi lines with EV >= 25%% vs sharp odds, Grok-checked (paper unless --live)")
    et.add_argument("--live", action="store_true", help="real orders; also needs ARB_ENABLE_LIVE=yes")
    et.add_argument("--min-ev", type=float, default=None, help="minimum EV, 0.25 = 25%%")
    et.add_argument("--max-stake", type=float, default=None, help="max dollars per bet (default 1)")
    et.add_argument("--daily-cap", type=float, default=None, help="max dollars bet per day (default 5)")
    et.add_argument("--every", type=float, default=None, help="repeat every N minutes (default: one pass)")
    et.add_argument("--minutes", type=float, default=None, help="stop after N minutes")
    et.set_defaults(f=cmd_ev_trade)
    tr = sp.add_parser("trades", help="trade log with P&L (settles finished games); --watch shows new trades live")
    tr.add_argument("--watch", action="store_true", help="print each new trade as it happens")
    tr.add_argument("--db", default="data/arb.sqlite"); tr.add_argument("--csv", default="scans/trades.csv")
    tr.add_argument("--md", default="scans/trades.md"); tr.set_defaults(f=cmd_trades)
    sb = sp.add_parser("speedbot", help="streaming BTC 15-min speed bot (paper unless --live)")
    sb.add_argument("--live", action="store_true"); sb.add_argument("--edge", type=float, default=0.10)
    sb.add_argument("--stake", type=float, default=1.0); sb.add_argument("--minutes", type=float, default=None)
    sb.add_argument("--book", choices=["auto", "ws", "rest"], default="auto"); sb.set_defaults(f=cmd_speedbot)
    sp.add_parser("speedbot-report").set_defaults(f=cmd_speedbot_report)
    fw = sp.add_parser("forward", help="live paper forward test on all 15-min up/down markets")
    fw.add_argument("--hours", type=float, default=3.0); fw.set_defaults(f=cmd_forward)
    sp.add_parser("forward-report").set_defaults(f=cmd_forward_report)
    ub = sp.add_parser("updown-backtest", help="binary-option model vs real Kalshi up/down trades")
    ub.add_argument("--series", default="KXBTC15M"); ub.add_argument("--product", default="BTC-USD")
    ub.set_defaults(f=cmd_updown_backtest)
    pl.add_argument("--stake", type=float, default=5.0); pl.add_argument("--ev-only", action="store_true"); pl.set_defaults(f=cmd_pnl)
    a = p.parse_args()
    if getattr(a, "live", False):          # every command: real orders need the flag AND the env var
        from .arb import LIVE_ENV, live_enabled
        if not live_enabled():
            sys.exit(f"Live trading needs both --live and {LIVE_ENV}=yes in the environment. Nothing was sent.")
    a.f(a)


if __name__ == "__main__":
    main()
