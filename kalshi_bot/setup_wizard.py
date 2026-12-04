"""Interactive setup:  python -m kalshi_bot setup   (re-check keys only: setup --check)

1. checks Python and installs the packages the bot needs
2. asks for your Kalshi and Polymarket US API keys (secrets are typed hidden, never printed)
3. checks both keys with READ-ONLY balance calls (no orders)
4. sets starter limits and the leagues to scan
5. writes .env (owner-only permissions, git-ignored); live stays OFF unless you type LIVE
6. runs a short paper scan
7. optionally schedules runs at 7:00 and 16:00 on this computer (cron)

Nothing in this wizard places an order.
"""
import base64
import getpass
import os
import shutil
import stat
import subprocess
import sys

from . import envfile

KEYS = ("KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH", "POLYMARKET_KEY_ID", "POLYMARKET_SECRET_KEY")
SECRET = {"POLYMARKET_SECRET_KEY"}
STARTER_LIMITS = [
    ("ARB_MAX_COST", "Max stake per arb, dollars (both legs)", "3"),
    ("ARB_MAX_CONTRACTS", "Max contracts per arb", "3"),
    ("ARB_MAX_OPEN_EXPOSURE", "Max open exposure, dollars", "20"),
    ("ARB_DAILY_COST_CAP", "Max staked per day, dollars", "30"),
    ("ARB_DAILY_LOSS_LIMIT", "Daily loss limit, dollars (live trading stops for the day)", "5"),
]
SECTIONS = [
    ("Kalshi API key (live only)", ["KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"]),
    ("Polymarket US API key (live only)", ["POLYMARKET_KEY_ID", "POLYMARKET_SECRET_KEY"]),
    ("Live switch: real orders need this = yes AND the --live flag (./start.sh live)", ["ARB_ENABLE_LIVE"]),
    ("Leagues (men's only)", ["ARB_LEAGUES"]),
    ("Limits", [k for k, _, _ in STARTER_LIMITS]),
    ("High-EV auto bets (python -m kalshi_bot ev-trade)", ["ODDS_API_KEY", "XAI_API_KEY", "ARB_EV_MIN",
                                                            "ARB_EV_MAX_STAKE", "ARB_EV_DAILY_CAP", "ARB_EV_DAILY_LOSS_LIMIT"]),
]
CRON_MARK = "# kalshi-pm-arb (added by setup)"


class IO:
    """Console input/output. Tests pass a scripted replacement."""
    def ask(self, prompt, default=""):
        got = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
        return got or default

    def secret(self, prompt):
        return getpass.getpass(f"{prompt} (hidden; Enter to keep the current one): ").strip()

    def say(self, text=""):
        print(text)


def yes(io, prompt, default=True):
    a = io.ask(prompt + (" (Y/n)" if default else " (y/N)"), "").lower()
    return default if not a else a.startswith("y")


# ------------------------------------------------------------------ checks (read-only)
def check_python():
    v = sys.version_info
    return (v.major, v.minor) >= (3, 10), f"Python {v.major}.{v.minor}"


def missing_packages():
    out = []
    for mod in ("requests", "cryptography"):
        try:
            __import__(mod)
        except ImportError:
            out.append(mod)
    return out


def check_pem(path):
    """(ok, message). Loads the Kalshi private key file without printing it."""
    path = os.path.expanduser(path or "")
    if not path or not os.path.isfile(path):
        return False, "file not found"
    try:
        from cryptography.hazmat.primitives import serialization
        with open(path, "rb") as fh:
            serialization.load_pem_private_key(fh.read(), password=None)
    except Exception as e:  # noqa: BLE001
        return False, f"not a readable private key ({type(e).__name__})"
    mode = os.stat(path).st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        return True, "loaded, but other users on this computer can read it (setup can fix this)"
    return True, "loaded"


def check_pm_secret(secret):
    try:
        raw = base64.b64decode(secret, validate=True)
    except Exception:  # noqa: BLE001
        return False, "not valid base64"
    if len(raw) < 32:
        return False, "too short for an Ed25519 key"
    try:
        from cryptography.hazmat.primitives.asymmetric import ed25519
        ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32])
    except Exception as e:  # noqa: BLE001
        return False, f"not an Ed25519 key ({type(e).__name__})"
    return True, "looks valid"


def _http_reason(e):
    r = getattr(e, "response", None)
    code = getattr(r, "status_code", None)
    if code in (401, 403):
        return f"rejected by the venue (HTTP {code}): wrong key, or the key lacks permission"
    return f"{type(e).__name__}" + (f" (HTTP {code})" if code else "")


def kalshi_balance(values):
    """Read-only: GET /portfolio/balance. Returns (ok, message)."""
    try:
        from .client import KalshiClient
        from .config import Config
        cfg = Config(key_id=values["KALSHI_KEY_ID"], private_key_path=os.path.expanduser(values["KALSHI_PRIVATE_KEY_PATH"]))
        cents = KalshiClient(cfg).balance_cents()
        return True, f"key works, balance ${cents / 100:,.2f}"
    except Exception as e:  # noqa: BLE001
        return False, _http_reason(e)


def pm_balance(values):
    """Read-only: GET /v1/account/balances. Returns (ok, message)."""
    try:
        from .arb import PolyClient
        pm = PolyClient(values["POLYMARKET_KEY_ID"], values["POLYMARKET_SECRET_KEY"])
        b = (pm.balances().get("balances") or [{}])[0]
        return True, f"key works, buying power ${float(b.get('buyingPower') or 0):,.2f}"
    except Exception as e:  # noqa: BLE001
        return False, _http_reason(e)


def gitignored(path=".env"):
    if not shutil.which("git"):
        return None
    r = subprocess.run(["git", "check-ignore", "-q", path], capture_output=True)
    return r.returncode == 0 if r.returncode in (0, 1) else None


# ------------------------------------------------------------------ schedule
def cron_lines(repo, mode):
    return [f"0 7,16 * * * cd '{repo}' && ./start.sh once {mode} >> data/scheduled.log 2>&1 {CRON_MARK}"]


def merge_crontab(current, repo, mode):
    """Current crontab text with any earlier setup line replaced by the new one."""
    kept = [l for l in (current or "").splitlines() if CRON_MARK not in l]
    return "\n".join(kept + cron_lines(repo, mode)) + "\n"


def install_cron(repo, mode):
    if not shutil.which("crontab"):
        return False, "cron is not available here (on Windows use Task Scheduler or WSL)"
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    new = merge_crontab(cur.stdout if cur.returncode == 0 else "", repo, mode)
    r = subprocess.run(["crontab", "-"], input=new, capture_output=True, text=True)
    return r.returncode == 0, (r.stderr.strip() or "installed")


# ------------------------------------------------------------------ the wizard
def run(io=None, path=".env", repo=None, verify=True, paper_scan=None, cron=None, install=None):
    io = io or IO()
    repo = repo or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    paper_scan = paper_scan or (lambda: subprocess.run([sys.executable, "-m", "kalshi_bot", "paper-run", "--minutes", "1",
                                                        "--no-events"], cwd=repo).returncode)
    cron = cron or install_cron
    install = install or (lambda: subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                                                  os.path.join(repo, "requirements.txt")]).returncode)
    io.say("Kalshi / Polymarket US arb bot setup. Nothing here places an order.\n")

    # 1. Python and packages
    ok, ver = check_python()
    io.say(f"[1/7] {ver}: {'OK' if ok else 'too old; install Python 3.10 or newer'}")
    if not ok:
        return 1
    miss = missing_packages()
    if miss:
        io.say(f"      missing packages: {', '.join(miss)}")
        if yes(io, "      Install them now with pip?"):
            if install() != 0:
                io.say("      pip failed. Run: pip install -r requirements.txt")
                return 1
        else:
            return 1
    else:
        io.say("      packages: OK")

    values = envfile.read(path)
    values.setdefault("ARB_ENABLE_LIVE", "no")

    # 2. keys
    io.say("\n[2/7] API keys. Press Enter to skip a venue (paper mode needs no keys).")
    io.say("      Kalshi: kalshi.com > Account > API keys (gives a key ID and a .pem file).")
    io.say("      Polymarket US: polymarket.us/developer (gives a key ID and a secret).")
    k_id = io.ask("      Kalshi key ID", values.get("KALSHI_KEY_ID", ""))
    if k_id:
        values["KALSHI_KEY_ID"] = k_id
        while True:
            pem = os.path.expanduser(io.ask("      Path to the Kalshi .pem file", values.get("KALSHI_PRIVATE_KEY_PATH", "")))
            good, msg = check_pem(pem)
            io.say(f"      .pem: {msg}")
            if good:
                values["KALSHI_PRIVATE_KEY_PATH"] = os.path.abspath(pem)
                if "other users" in msg and yes(io, "      Make the .pem readable only by you?"):
                    os.chmod(pem, stat.S_IRUSR | stat.S_IWUSR)
                break
            if not yes(io, "      Try another path?"):
                values.pop("KALSHI_KEY_ID", None); values.pop("KALSHI_PRIVATE_KEY_PATH", None)
                break
    pm_id = io.ask("      Polymarket US key ID", values.get("POLYMARKET_KEY_ID", ""))
    if pm_id:
        values["POLYMARKET_KEY_ID"] = pm_id
        while True:
            sec = io.secret("      Polymarket US secret key") or values.get("POLYMARKET_SECRET_KEY", "")
            good, msg = check_pm_secret(sec)
            io.say(f"      secret: {msg}")
            if good:
                values["POLYMARKET_SECRET_KEY"] = sec
                break
            if not yes(io, "      Try again?"):
                values.pop("POLYMARKET_KEY_ID", None); values.pop("POLYMARKET_SECRET_KEY", None)
                break

    # 3. read-only verification
    io.say("\n[3/7] Checking keys with read-only balance requests (no orders)...")
    have_k = bool(values.get("KALSHI_KEY_ID") and values.get("KALSHI_PRIVATE_KEY_PATH"))
    have_p = bool(values.get("POLYMARKET_KEY_ID") and values.get("POLYMARKET_SECRET_KEY"))
    k_ok = p_ok = False
    if verify and have_k:
        k_ok, msg = kalshi_balance(values); io.say(f"      Kalshi: {msg}")
    else:
        io.say("      Kalshi: no key entered (paper only)" if not have_k else "      Kalshi: skipped")
    if verify and have_p:
        p_ok, msg = pm_balance(values); io.say(f"      Polymarket US: {msg}")
    else:
        io.say("      Polymarket US: no key entered (paper only)" if not have_p else "      Polymarket US: skipped")

    # 4. leagues and limits
    io.say("\n[4/7] Leagues (men's only: nfl, ncaaf, nba, ncaamb) and starter limits. Enter keeps the value shown.")
    values["ARB_LEAGUES"] = io.ask("      Leagues", values.get("ARB_LEAGUES", "nfl,ncaaf,nba,ncaamb"))
    for key, label, default in STARTER_LIMITS:
        while True:
            v = io.ask(f"      {label}", values.get(key, default))
            try:
                if float(v) <= 0:
                    raise ValueError
                values[key] = v
                break
            except ValueError:
                io.say("      enter a positive number")

    # 5. live switch
    io.say("\n[5/7] Live trading sends real orders with real money.")
    live_possible = k_ok and p_ok
    if not live_possible:
        io.say("      Live stays OFF: both keys must pass the check above first.")
        values["ARB_ENABLE_LIVE"] = "no"
    else:
        cur = values.get("ARB_ENABLE_LIVE", "no")
        a = io.ask("      Type LIVE to allow live trading, or press Enter to keep it "
                   + ("ON" if cur == "yes" else "OFF (recommended until paper results look right)"), "")
        if a == "LIVE":
            values["ARB_ENABLE_LIVE"] = "yes"
        elif a.lower() in ("off", "no"):
            values["ARB_ENABLE_LIVE"] = "no"
        io.say(f"      Live is {'ALLOWED (still needs ./start.sh live)' if values['ARB_ENABLE_LIVE'] == 'yes' else 'OFF'}.")

    envfile.write(values, path, SECTIONS)
    ign = gitignored(path)
    io.say(f"\n      Saved {path} (only you can read it)"
           + ("" if ign is None else ("; git ignores it" if ign else "; WARNING: git does not ignore it, add .env to .gitignore")))

    # 6. paper scan
    io.say("\n[6/7] Paper scan")
    if yes(io, "      Run a 1-minute paper scan now?"):
        rc = paper_scan()
        io.say("      done" if rc == 0 else f"      the scan exited with code {rc}; see the output above")

    # 7. schedule
    io.say("\n[7/7] Schedule (7:00 and 16:00 every day, in this computer's time zone)")
    mode = "live" if values["ARB_ENABLE_LIVE"] == "yes" else "paper"
    if yes(io, f"      Schedule {mode} runs with cron?", default=False):
        ok, msg = cron(repo, mode)
        io.say(f"      {msg}")
    io.say("\nNext:  ./start.sh paper   (runs in the background)   ./start.sh status   ./start.sh stop")
    io.say("       python -m kalshi_bot paper-report   (what it found)")
    if mode == "live":
        io.say("       ./start.sh live    (real orders; start with the small limits above)")
    return 0


def check(path=".env", io=None):
    """Re-run the read-only key checks using .env."""
    io = io or IO()
    values = envfile.read(path)
    rc = 0
    if values.get("KALSHI_KEY_ID") and values.get("KALSHI_PRIVATE_KEY_PATH"):
        ok, msg = kalshi_balance(values); io.say(f"Kalshi: {msg}"); rc |= 0 if ok else 1
    else:
        io.say("Kalshi: no key in .env")
    if values.get("POLYMARKET_KEY_ID") and values.get("POLYMARKET_SECRET_KEY"):
        ok, msg = pm_balance(values); io.say(f"Polymarket US: {msg}"); rc |= 0 if ok else 1
    else:
        io.say("Polymarket US: no key in .env")
    io.say(f"Live switch (ARB_ENABLE_LIVE): {values.get('ARB_ENABLE_LIVE', 'no')}")
    return rc
