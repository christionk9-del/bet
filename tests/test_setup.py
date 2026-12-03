"""Setup wizard, .env handling and start.sh. No test talks to a venue: balance checks are faked."""
import base64
import os
import stat
import subprocess

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

from kalshi_bot import envfile, setup_wizard as W

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class Script(W.IO):
    """Answers prompts in order; records everything shown."""
    def __init__(self, answers, secrets=()):
        self.answers, self.secrets, self.shown, self.prompts = list(answers), list(secrets), [], []

    def ask(self, prompt, default=""):
        self.prompts.append(prompt)
        a = self.answers.pop(0) if self.answers else ""
        return a or default

    def secret(self, prompt):
        self.prompts.append(prompt)
        return self.secrets.pop(0) if self.secrets else ""

    def say(self, text=""):
        self.shown.append(text)

    @property
    def text(self):
        return "\n".join(self.shown + self.prompts)


@pytest.fixture
def keys(tmp_path):
    pem = tmp_path / "kalshi.pem"
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem.write_bytes(k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    os.chmod(pem, 0o644)
    raw = ed25519.Ed25519PrivateKey.generate().private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                                            serialization.NoEncryption())
    return str(pem), base64.b64encode(raw).decode()


@pytest.fixture
def fake_checks(monkeypatch):
    state = {"k": True, "p": True, "calls": []}
    monkeypatch.setattr(W, "kalshi_balance", lambda v: (state["calls"].append("k") or state["k"], "key works, balance $12.00"))
    monkeypatch.setattr(W, "pm_balance", lambda v: (state["calls"].append("p") or state["p"], "key works, buying power $8.00"))
    monkeypatch.setattr(W, "missing_packages", lambda: [])
    return state


def answers(pem, live="", chmod=True):
    # kalshi id, pem path, [make pem private?], pm id, leagues, 5 limits, live, run paper scan?, schedule?
    return ["kid-1", pem] + (["y"] if chmod else []) + ["pmid-1", "", "", "", "", "", "", live, "n", "n"]


def test_wizard_writes_private_env_and_never_shows_the_secret(tmp_path, keys, fake_checks):
    pem, secret = keys
    io = Script(answers(pem), [secret])
    env = tmp_path / ".env"
    assert W.run(io, path=str(env), repo=str(tmp_path)) == 0
    assert stat.S_IMODE(os.stat(env).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(pem).st_mode) == 0o600                       # .pem locked down on request
    v = envfile.read(str(env))
    assert v["KALSHI_KEY_ID"] == "kid-1" and v["POLYMARKET_SECRET_KEY"] == secret
    assert v["KALSHI_PRIVATE_KEY_PATH"] == os.path.abspath(pem)
    assert v["ARB_ENABLE_LIVE"] == "no"                                       # live off unless LIVE is typed
    assert v["ARB_MAX_COST"] == "3" and v["ARB_DAILY_LOSS_LIMIT"] == "5" and v["ARB_LEAGUES"] == "nfl,ncaaf,nba,ncaamb"
    assert secret not in io.text
    assert fake_checks["calls"] == ["k", "p"]


def test_live_needs_typing_LIVE_and_both_keys_passing(tmp_path, keys, fake_checks):
    pem, secret = keys
    env = tmp_path / ".env"
    W.run(Script(answers(pem, live="yes"), [secret]), path=str(env), repo=str(tmp_path))
    assert envfile.read(str(env))["ARB_ENABLE_LIVE"] == "no"                 # "yes" is not "LIVE"
    W.run(Script(answers(pem, live="LIVE", chmod=False), [secret]), path=str(env), repo=str(tmp_path))
    assert envfile.read(str(env))["ARB_ENABLE_LIVE"] == "yes"
    fake_checks["p"] = False                                                  # a failing key turns live back off
    io = Script(["kid-1", pem, "pmid-1", "", "", "", "", "", "", "n", "n"], [secret])
    W.run(io, path=str(env), repo=str(tmp_path))
    assert envfile.read(str(env))["ARB_ENABLE_LIVE"] == "no" and "Live stays OFF" in io.text


def test_paper_only_setup_needs_no_keys(tmp_path, fake_checks):
    env = tmp_path / ".env"
    io = Script(["", "", "nba,nfl", "", "", "", "", "", "n", "n"])
    assert W.run(io, path=str(env), repo=str(tmp_path)) == 0
    v = envfile.read(str(env))
    assert "KALSHI_KEY_ID" not in v and v["ARB_ENABLE_LIVE"] == "no" and v["ARB_LEAGUES"] == "nba,nfl"
    assert fake_checks["calls"] == []


def test_bad_pem_and_bad_secret_are_rejected(tmp_path, keys, fake_checks):
    pem, secret = keys
    bad = tmp_path / "bad.pem"; bad.write_text("not a key")
    io = Script(["kid", str(bad), "y", pem, "n", "pmid", "y", "", "", "", "", "", "", "", "n", "n"], ["@@not-base64@@", secret])
    W.run(io, path=str(tmp_path / ".env"), repo=str(tmp_path))
    v = envfile.read(str(tmp_path / ".env"))
    assert v["KALSHI_PRIVATE_KEY_PATH"] == os.path.abspath(pem) and v["POLYMARKET_SECRET_KEY"] == secret
    assert "not a readable private key" in io.text and "not valid base64" in io.text
    assert W.check_pm_secret(base64.b64encode(b"short").decode())[0] is False


def test_rerun_keeps_saved_secret_when_enter_is_pressed(tmp_path, keys, fake_checks):
    pem, secret = keys
    env = tmp_path / ".env"
    W.run(Script(answers(pem), [secret]), path=str(env), repo=str(tmp_path))
    W.run(Script(answers("", chmod=False), [""]), path=str(env), repo=str(tmp_path))   # Enter everywhere
    v = envfile.read(str(env))
    assert v["POLYMARKET_SECRET_KEY"] == secret and v["KALSHI_KEY_ID"] == "kid-1"


def test_envfile_round_trip_and_load_never_overrides_shell(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    envfile.write({"A_KEY": "x+y/z=", "ARB_MAX_COST": "3"}, str(p))
    assert envfile.read(str(p)) == {"A_KEY": "x+y/z=", "ARB_MAX_COST": "3"}
    assert envfile.parse("export X=1   # note\nY='a # b'\n# Z=3\n") == {"X": "1", "Y": "a # b"}
    monkeypatch.setenv("ARB_MAX_COST", "9"); monkeypatch.delenv("A_KEY", raising=False)
    assert envfile.load(str(p)) == ["A_KEY"] and os.environ["ARB_MAX_COST"] == "9"
    # bash reads the same file the same way
    out = subprocess.run(["bash", "-c", f"set -a; . '{p}'; echo \"$A_KEY|$ARB_MAX_COST\""], capture_output=True, text=True,
                         env={"PATH": os.environ["PATH"]}).stdout.strip()
    assert out == "x+y/z=|3"


def test_crontab_merge_is_idempotent():
    once = W.merge_crontab("MAILTO=''\n", "/opt/bet", "paper")
    twice = W.merge_crontab(once, "/opt/bet", "live")
    assert twice.count(W.CRON_MARK) == 1 and "once live" in twice and "MAILTO" in twice
    assert "0 7,16 * * *" in twice


def test_env_example_and_gitignore_keep_keys_out_of_git():
    with open(os.path.join(REPO, ".gitignore")) as fh:
        assert ".env" in fh.read().split()
    ex = envfile.read(os.path.join(REPO, ".env.example"))
    assert ex["ARB_ENABLE_LIVE"] == "no" and ex["POLYMARKET_SECRET_KEY"].startswith("your-")


# ---- start.sh
def sh(tmp_path, *args, env_text=""):
    envf = tmp_path / "test.env"; envf.write_text(env_text)
    env = {"PATH": os.environ["PATH"], "BOT_ENV_FILE": str(envf), "BOT_DATA_DIR": str(tmp_path / "data"), "HOME": str(tmp_path)}
    return subprocess.run([os.path.join(REPO, "start.sh"), *args], capture_output=True, text=True, env=env, timeout=30)


def test_start_live_refuses_without_live_switch_or_keys(tmp_path):
    r = sh(tmp_path, "live")
    assert r.returncode == 1 and "Live is OFF" in r.stdout
    r = sh(tmp_path, "live", env_text="ARB_ENABLE_LIVE=yes\n")
    assert r.returncode == 1 and "Missing KALSHI_KEY_ID" in r.stdout
    r = sh(tmp_path, "once", "live")
    assert r.returncode == 1 and "Live is OFF" in r.stdout
    assert not (tmp_path / "data" / "arb.pid").exists()                     # nothing was started


def test_stop_status_and_tripped_kill_switch(tmp_path):
    r = sh(tmp_path, "stop")
    assert r.returncode == 0 and (tmp_path / "data" / "KILL").exists()
    assert "Kill switch: ON" in sh(tmp_path, "status").stdout
    (tmp_path / "data" / "KILL").write_text("unwind not verified: 3 contracts still open\n")   # tripped by the bot
    r = sh(tmp_path, "paper")
    assert r.returncode == 1 and "tripped its kill switch" in r.stdout and "--clear-kill" in r.stdout
    assert (tmp_path / "data" / "KILL").exists()
    assert sh(tmp_path, "bogus").returncode == 2
