#!/usr/bin/env python3
"""Scheduled paper scan: run the Kalshi/Polymarket arb scanner in paper mode (it cannot place
orders), then write scans/latest.md and append scans/history.csv.

  python3 scripts/hourly_scan.py [--minutes 8]
"""
import argparse, csv, json, os, sqlite3, subprocess, sys, time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "arb.sqlite")


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--minutes", type=float, default=8)
    a = ap.parse_args()
    os.makedirs(os.path.join(ROOT, "data"), exist_ok=True)
    start = time.time()
    env = {k: v for k, v in os.environ.items() if k != "ARB_ENABLE_LIVE"}       # paper only, always
    proc = subprocess.run([sys.executable, "-m", "kalshi_bot", "arb", "--minutes", str(a.minutes)],
                          cwd=ROOT, capture_output=True, text=True, timeout=a.minutes * 60 + 900, env=env)
    log = (proc.stdout + proc.stderr).splitlines()
    rows, cands = [], []
    if os.path.exists(DB):
        con = sqlite3.connect(DB)
        rows = con.execute("SELECT kind, pair, a_venue, a_market, a_side, a_limit, b_venue, b_market, b_side, b_limit, n, "
                           "total_cost, profit, edge, persisted_1s, status, detail FROM opps WHERE ts >= ? AND mode = 'paper' "
                           "ORDER BY edge DESC", (start,)).fetchall()
        cands = con.execute("SELECT status, checks FROM candidates WHERE ts >= ?", (start,)).fetchall()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    locks = [r for r in rows if r[15] == "paper"]
    review = [r for r in rows if r[15] == "needs_review"]
    suspect = [r for r in rows if r[15] == "suspect"]
    by = {}
    why = {}
    for status, checks in cands:
        by[status] = by.get(status, 0) + 1
        if status == "rejected":
            first = next((c[0] for c in json.loads(checks) if c[1] is False), "other")
            why[first] = why.get(first, 0) + 1

    out = [f"# Paper scan: {now}", "",
           f"Paper only. Scanned Kalshi vs Polymarket US for {a.minutes:g} minutes.", "",
           f"- Games checked: {len(cands)} (verified matches {by.get('verified', 0)}, needs review {by.get('review', 0)}, "
           f"rejected {by.get('rejected', 0)})",
           "- Rejected because: " + (", ".join(f"{k} {v}" for k, v in sorted(why.items(), key=lambda x: -x[1])) or "none"),
           f"- **Verified locks: {len(locks)}** (held 1s: {sum(r[14] for r in locks)}), "
           f"estimated profit after fees and slippage ${sum(r[12] for r in locks if r[14]):.2f}",
           f"- Not counted: {len(review)} needs-review, {len(suspect)} suspect (edge too large to be real)",
           f"- Scanner exit code: {proc.returncode}", ""]
    def table(title, rs):
        if not rs:
            return []
        t = ["", f"## {title}", "", "| pair | buy A | buy B | contracts | cost | profit | edge c/pair | note |", "|---|---|---|---|---|---|---|---|"]
        for r in rs[:25]:
            t.append(f"| {r[1]} | {r[2]} {r[3]} {r[4]} @ {r[5]:.3f} | {r[6]} {r[7]} {r[8]} @ {r[9]:.3f} | {r[10]} | "
                     f"${r[11]:.2f} | ${r[12]:.2f} | {100 * r[13]:.1f} | {(r[16] or '')[:90]} |")
        return t
    out += table("Verified locks", locks) + table("Needs review (not traded)", review) + table("Suspect (mismatch likely)", suspect)
    if not rows:
        out.append("No pair priced under $1.00 after fees and slippage. Matched game winners usually cost 99 to 100.5 cents.")
    notes = [l for l in log if any(k in l for k in ("[REVIEW]", "[events]", "Error", "[KILL]"))][-15:]
    if notes:
        out += ["", "## Scanner notes", "```", *notes, "```"]
    out += ["", "A verified lock is not a guaranteed profit: fills, fees and settlement rules can still differ."]
    os.makedirs(os.path.join(ROOT, "scans"), exist_ok=True)
    with open(os.path.join(ROOT, "scans", "latest.md"), "w") as fh:
        fh.write("\n".join(out) + "\n")

    hist = os.path.join(ROOT, "scans", "history.csv")
    cols = ["time_utc", "minutes", "games_checked", "verified_matches", "rejected", "verified_locks", "needs_review",
            "suspect", "best_edge_c", "est_profit", "exit_code"]
    new = not os.path.exists(hist) or open(hist).readline().strip() != ",".join(cols)
    with open(hist, "w" if new else "a", newline="") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(cols)
        w.writerow([now, a.minutes, len(cands), by.get("verified", 0), by.get("rejected", 0), len(locks), len(review),
                    len(suspect), round(100 * max((r[13] for r in locks), default=0), 2),
                    round(sum(r[12] for r in locks if r[14]), 2), proc.returncode])
    print("\n".join(out))


if __name__ == "__main__":
    main()
