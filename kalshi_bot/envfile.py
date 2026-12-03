"""Read and write the .env file that holds your settings and API keys.

The bot loads .env automatically (without overriding variables already set in the shell),
so `python -m kalshi_bot ...` and ./start.sh work right after `python -m kalshi_bot setup`.
Values are never printed.
"""
import os
import re
import stat
import tempfile

DEFAULT_PATH = ".env"
_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def _value(raw):
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        q = raw[0]
        end = raw.find(q, 1)
        return raw[1:end] if end > 0 else raw[1:]
    return re.split(r"\s+#", raw, maxsplit=1)[0].strip()


def parse(text):
    out = {}
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = _LINE.match(line)
        if m:
            out[m.group(1)] = _value(m.group(2))
    return out


def read(path=DEFAULT_PATH):
    try:
        with open(path) as fh:
            return parse(fh.read())
    except FileNotFoundError:
        return {}


def load(path=None):
    """Put .env values into os.environ unless already set. Returns the names loaded."""
    path = path or os.environ.get("BOT_ENV_FILE", DEFAULT_PATH)
    loaded = []
    for k, v in read(path).items():
        if k not in os.environ:
            os.environ[k] = v
            loaded.append(k)
    return loaded


def _quote(v):
    v = str(v)
    if "'" in v or "\n" in v:
        raise ValueError("values may not contain quotes or newlines")
    return f"'{v}'"


def write(values, path=DEFAULT_PATH, sections=()):
    """Write values (dict) to path with owner-only permissions (0600), atomically.
    sections: [(title, [keys])] to group keys with comments; other keys go at the end."""
    lines = ["# Written by `python -m kalshi_bot setup`. Keep this file private: it holds your API keys.",
             "# It is git-ignored. Edit by hand or rerun setup.", ""]
    done = set()
    for title, keys in sections:
        present = [k for k in keys if k in values]
        if not present:
            continue
        lines.append(f"# --- {title}")
        lines += [f"{k}={_quote(values[k])}" for k in present]
        lines.append("")
        done.update(present)
    rest = [k for k in values if k not in done]
    if rest:
        lines.append("# --- other")
        lines += [f"{k}={_quote(values[k])}" for k in rest]
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".env.tmp")
    try:
        os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    return path
