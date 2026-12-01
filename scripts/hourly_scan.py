#!/usr/bin/env python3
"""Hourly paper scan: run the Kalshi/Polymarket arb scanner (paper only, never --live),
then write scans/latest.md and append scans/history.csv for Grok and the owner to read.

  python3 scripts/hourly_scan.py [--minutes 8]
"""
import argparse, csv, os, sqlite3, subprocess, sys, time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "arb.sqlite")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--minutes", type=float, default=8)
    a = ap.parse_args()
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    start = time.time()
    proc = subprocess.run([sys.executable, "-m", "kalshi_bot", "arb", "--minutes", str(a.minutes)],
                          cwd=ROOT, capture_output=True, text=True, timeout=a.minutes * 60 + 600)
    log = (proc.stdout + proc.stderr).splitlines()
    rows = []
    if os.path.exists(DB):
        con = sqlite3.connect(DB)
        rows = con.execute("SELECT ts, kind, pair, a_venue, a_market, a_side, a_limit, b_venue, b_market, b_side, "
                           "b_limit, n, total_cost, profit, edge, persisted_1s, status FROM opps "
                           "WHERE ts >= ? AND mode = 'paper' ORDER BY edge DESC", (start,)).fetchall()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    real = [r for r in rows if r[16] != "suspect"]
    notes = [l for l in log if any(k in l.lower() for k in ("event", "suspect", "error", "429"))][-25:]

    out = [f"# Hourly scan: {now}", "",
           f"Paper only. Scanned Kalshi vs Polymarket US for {a.minutes:g} minutes (sports and events).", "",
           f"- Opportunities: **{len(real)}** real, {len(rows) - len(real)} flagged suspect (likely mismatched markets)",
           f"- Scanner exit code: {proc.returncode}", ""]
    if rows:
        out += ["| kind | pair | buy A | buy B | contracts | cost | profit | edge c/pair | held 1s | status |",
                "|---|---|---|---|---|---|---|---|---|---|"]
        for r in rows[:30]:
            out.append(f"| {r[1]} | {r[2]} | {r[3]} {r[4]} {r[5]} @ {r[6]:.3f} | {r[7]} {r[8]} {r[9]} @ {r[10]:.3f} | "
                       f"{r[11]} | ${r[12]:.2f} | ${r[13]:.2f} | {100 * r[14]:.1f} | {'yes' if r[15] else 'no'} | {r[16]} |")
    else:
        out.append("No arbs found this hour. Game-winner pairs usually cost 99 to 100.5 cents before fees.")
    if notes:
        out += ["", "## Scanner notes (event matches to review, errors)", "```", *notes, "```"]
    out += ["", "Grok: verify anything above on both venues before calling it real. Post leads in `grok/inbox.md`."]
    with open(os.path.join(ROOT, "scans", "latest.md"), "w") as fh:
        fh.write("\n".join(out) + "\n")

    hist = os.path.join(ROOT, "scans", "history.csv")
    new = not os.path.exists(hist)
    with open(hist, "a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(["time_utc", "minutes", "real_opps", "suspect_opps", "best_edge_c", "total_profit", "exit_code"])
        w.writerow([now, a.minutes, len(real), len(rows) - len(real),
                    round(100 * max((r[14] for r in real), default=0), 2),
                    round(sum(r[13] for r in real), 2), proc.returncode])
    print("\n".join(out))


if __name__ == "__main__":
    main()
