"""Which accounts exist, which one is live, and how much usage each has left.

Readings come from two places, freshest wins:
  * account-toggler's state file: it polls every saved Claude and Codex account and the
    Antigravity login (~/.local/state/account-toggler/state.json);
  * T3's own reading of each provider's live login (server.getConfig -> usageLimits).
Which account is live comes from the account CLIs the Subscriptions page uses:
  ~/.claude-accounts/current and `codex-account list --json`.
"""
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path

HOME = Path.home()
TOGGLER_STATE = Path(os.environ.get("TOGGLER_STATE") or HOME / ".local/state/account-toggler/state.json")
CLAUDE_ACC_DIR = Path(os.environ.get("CLAUDE_ACCOUNTS_DIR") or HOME / ".claude-accounts")
CLAUDE_ACCOUNT_BIN = os.environ.get("CLAUDE_ACCOUNT_BIN") or str(HOME / ".local/bin/claude-account")
CODEX_ACCOUNT_BIN = os.environ.get("CODEX_ACCOUNT_BIN") or str(HOME / ".local/bin/codex-account")
ANTIGRAVITY_ACCOUNT = "google"  # one Antigravity login; it has no saved-account switcher


def parse_time(value):
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


# ---------------------------------------------------------------------------- live accounts

def claude_accounts():
    """(names, active name, time of the last switch) from ~/.claude-accounts."""
    names = sorted(p.name for p in CLAUDE_ACC_DIR.iterdir()
                   if p.is_dir() and (p / "credentials.json").exists()) if CLAUDE_ACC_DIR.exists() else []
    cur = CLAUDE_ACC_DIR / "current"
    try:
        active, switched_at = cur.read_text().strip() or None, cur.stat().st_mtime
    except OSError:
        active, switched_at = None, None
    return names, active, switched_at


def codex_accounts():
    """(names, active name) from `codex-account list --json`; ([], None) when unavailable."""
    try:
        out = subprocess.run([CODEX_ACCOUNT_BIN, "list", "--json"], capture_output=True, text=True, timeout=30)
        data = json.loads(out.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return [], None
    items = data if isinstance(data, list) else data.get("accounts", [])
    names = [a["name"] for a in items if a.get("name")]
    active = next((a["name"] for a in items if a.get("active")), None)
    return names, active


# ---------------------------------------------------------------------------- readings

def toggler_windows(entry):
    """account-toggler's {"windows": {id: {"u", "resets_at"}}} -> [{"id", "used", "resets_at"}]."""
    if not entry:
        return None, None
    wins = entry.get("windows") or {}
    out = [{"id": wid, "used": float(w.get("u") or 0.0), "resets_at": parse_time(w.get("resets_at"))}
           for wid, w in wins.items() if isinstance(w, dict)]
    if entry.get("limit_reached"):
        out = [dict(w, used=100.0) for w in out] or [{"id": "limit", "used": 100.0, "resets_at": None}]
    at = parse_time(entry.get("fetched_at")) or parse_time(entry.get("checked_at"))
    return (out or None), at


def t3_windows(usage_limits):
    """T3's provider.usageLimits -> ([{"id", "used", "resets_at"}], checked_at)."""
    if not usage_limits or not usage_limits.get("windows"):
        return None, None
    out = [{"id": w["id"], "used": float(w.get("usedPercent") or 0.0), "resets_at": parse_time(w.get("resetsAt"))}
           for w in usage_limits["windows"] if w.get("id")]
    return out, parse_time(usage_limits.get("checkedAt"))


def freshest(*readings):
    best = (None, None)
    for windows, at in readings:
        if windows and (best[1] is None or (at or 0) > best[1]):
            best = (windows, at or 0)
    return best


def build_accounts(t3_usage, codex_effective=None, marks=(), toggler=None, claude=None, codex=None,
                   codex_since=None):
    """{provider: [account]} with each account's windows, live flag and failure marks.

    t3_usage:        {provider: usageLimits dict} from server.getConfig
    codex_effective: the account T3's running Codex server signed in with (None: same as live)
    codex_since:     when that server started on that account; given, T3's Codex reading counts
                     only if taken after it, and an unknown codex_effective gets no T3 reading
    """
    toggler = load_json(TOGGLER_STATE, {}) if toggler is None else toggler
    c_names, c_active, c_switched = claude_accounts() if claude is None else claude
    x_names, x_active = codex_accounts() if codex is None else codex

    def account(provider, name, active, windows, at):
        return {"provider": provider, "name": name, "active": active, "windows": windows, "checked_at": at,
                "marks": [m for m in marks if m["provider"] == provider and m["account"] == name], "usable": True}

    result = {"claudeAgent": [], "codex": [], "antigravity": []}

    t3_claude = t3_windows(t3_usage.get("claudeAgent"))
    for name in c_names:
        reading = toggler_windows((toggler.get("usage") or {}).get(name))
        if name == c_active and t3_claude[1] and (c_switched is None or t3_claude[1] > c_switched + 5):
            reading = freshest(reading, t3_claude)  # T3 reads the live login only
        result["claudeAgent"].append(account("claudeAgent", name, name == c_active, *reading))

    t3_codex = t3_windows(t3_usage.get("codex"))
    if codex_since is None:
        reading_owner = codex_effective or x_active
    else:
        reading_owner = codex_effective if t3_codex[1] and t3_codex[1] > codex_since + 5 else None
    for name in x_names:
        reading = toggler_windows((toggler.get("codex_usage") or {}).get(name))
        if reading_owner and name == reading_owner:
            reading = freshest(reading, t3_codex)  # T3 reads the account its Codex server holds
        result["codex"].append(account("codex", name, name == x_active, *reading))

    ag_reading = freshest(toggler_windows(toggler.get("antigravity")), t3_windows(t3_usage.get("antigravity")))
    result["antigravity"].append(account("antigravity", ANTIGRAVITY_ACCOUNT, True, *ag_reading))
    return result


# ---------------------------------------------------------------------------- switching

def switch_account(provider, name):
    """Make `name` the machine-wide login, exactly as the Subscriptions page's Switch does."""
    cli = {"claudeAgent": CLAUDE_ACCOUNT_BIN, "codex": CODEX_ACCOUNT_BIN}.get(provider)
    if cli is None:
        return False, f"{provider} has no account switcher"
    try:
        out = subprocess.run([cli, "use", name], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)
    text = " ".join(s.strip() for s in (out.stdout, out.stderr) if s.strip())
    return out.returncode == 0, redact(text)


def redact(text):
    import re
    return re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", "<email>", text)[:300]
