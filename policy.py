"""Pure decision logic: where should a thread that ran out of usage continue?

Nothing here talks to T3, the network or the disk, so it is unit-tested directly.

Order of preference for a thread that stopped on a usage limit:
  1. the same model on another account of the same provider (the account switch is
     machine-wide, like the Subscriptions page's switch),
  2. the matching model of the thread's group on another provider, on whichever
     provider/account has the most usage left,
  3. wait: nothing has room, try again on a later tick.

Model groups (the owner's rule): a thread moves only within its group.
  group 0: Claude Fable  <->  GPT Astra  (-> Gemini Neon on Antigravity; Gemini Carbon also maps here)
  group 1: Claude Opus   <->  Gemini Neon <-> GPT Sol
Models in neither group (Sonnet, Haiku, Hydrogen, Terra, Luna, ...) count as group 1.
"""
import time

PROVIDERS = ("claudeAgent", "codex", "antigravity")

GROUP_MATCHERS = (
    ("fable", "astra", "carbon"),
    ("opus", "sol", "neon"),
)
GROUPS = (
    {"claudeAgent": "fable", "codex": "astra", "antigravity": "neon"},
    {"claudeAgent": "opus", "codex": "sol", "antigravity": "neon"},
)
DEFAULT_GROUP = 1

PROVIDER_LABEL = {"claudeAgent": "Claude", "codex": "Codex", "antigravity": "Antigravity"}

# Reasoning effort: same level everywhere, nearest lower level where a provider lacks it.
EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max", "ultra")
EFFORT_ALIASES = {"ultrathink": "ultra", "minimal": "low", "off": "low", "none": "low"}
EFFORT_OPTION_IDS = ("effort", "reasoningEffort", "thought_level", "thinking")

MIN_HEADROOM = 10.0  # percent of a window that must be left before we send work to an account


# ---------------------------------------------------------------------------- models

def group_of(model):
    slug = (model or "").lower()
    for i, keywords in enumerate(GROUP_MATCHERS):
        if any(keyword in slug for keyword in keywords):
            return i
    return DEFAULT_GROUP


def pick_model(catalog, provider, keyword, overrides=None):
    """The newest catalog model of a family: catalogs list newer models first."""
    pinned = (overrides or {}).get(provider, {}).get(keyword)
    if pinned:
        return pinned if pinned in catalog.get(provider, {}).get("models", {}) else None
    for slug in catalog.get(provider, {}).get("order", []):
        low = slug.lower()
        if keyword in low and "orchestrator" not in low:
            return slug
    return None


def effort_rank(value):
    v = EFFORT_ALIASES.get(str(value).lower(), str(value).lower())
    return EFFORT_LADDER.index(v) if v in EFFORT_LADDER else None


def effort_descriptor(model_info):
    for d in (model_info or {}).get("options", []):
        if d.get("id") in EFFORT_OPTION_IDS:
            return d
    return None


def source_effort(selection, model_info):
    """The thread's effort value, or the model's default when it never set one."""
    for opt in selection.get("options") or []:
        if opt.get("id") in EFFORT_OPTION_IDS:
            return opt.get("value")
    d = effort_descriptor(model_info)
    if d:
        return d.get("default") or "medium"
    return "medium"


def map_effort(value, choices):
    """Highest choice at or below `value` on the shared ladder; else the lowest choice."""
    rank = effort_rank(value)
    ranked = [(effort_rank(c), c) for c in choices if effort_rank(c) is not None]
    if not ranked:
        return None
    if rank is None:
        rank = effort_rank("medium")
    below = [rc for rc in ranked if rc[0] <= rank]
    return max(below)[1] if below else min(ranked)[1]


def target_options(effort_value, model_info):
    d = effort_descriptor(model_info)
    if not d:
        return []
    mapped = map_effort(effort_value, d.get("values") or [])
    return [{"id": d["id"], "value": mapped}] if mapped else []


# ---------------------------------------------------------------------------- usage

def window_applies(provider, window_id, model):
    wid, slug = window_id.lower(), (model or "").lower()
    if provider == "claudeAgent":
        if wid in ("five_hour", "seven_day"):
            return True
        if wid.startswith("seven_day_"):  # model-specific weekly cap, e.g. seven_day_fable
            return wid[len("seven_day_"):] in slug
        return False
    if provider == "antigravity":
        if slug.startswith("gemini"):
            return wid.startswith("gemini")
        return wid.startswith("3p")
    return True  # codex: every window counts


def headroom(account, model, now=None):
    """Percent left in the tightest window that applies to `model`; None when unknown."""
    now = time.time() if now is None else now
    for mark in account.get("marks", []):
        if mark["until"] > now and (mark["scope"] == "all" or mark["scope"] in (model or "").lower()):
            return 0.0
    windows = account.get("windows")
    if not windows:
        return None
    used = 0.0
    for w in windows:
        if not window_applies(account["provider"], w["id"], model):
            continue
        resets = w.get("resets_at")
        if resets is not None and resets <= now:
            continue  # that window has reset since the reading
        used = max(used, float(w.get("used") or 0.0))
    return max(0.0, 100.0 - used)


def rank_key(h):
    """Known headroom first (most left first), then accounts we know nothing about."""
    return (h is not None, h if h is not None else 0.0)


# ---------------------------------------------------------------------------- decision

def decide(thread, accounts, catalog, now=None, min_headroom=MIN_HEADROOM, blocked=(), overrides=None):
    """Return a decision dict for one limited thread.

    thread:   {"provider", "model", "options"}  (its current selection)
    accounts: {provider: [account, ...]}; account = {"provider", "name", "active", "windows", "marks",
              "usable": bool}  (usable=False: can't be used right now, e.g. Codex needs a restart)
    catalog:  {provider: {"order": [slug...], "models": {slug: {"options": [descriptor...]}}, "enabled"}}
    blocked:  providers to leave out (for example after repeated failures)
    """
    now = time.time() if now is None else now
    provider, model = thread["provider"], thread["model"]
    effort = source_effort(thread, catalog.get(provider, {}).get("models", {}).get(model))

    def candidates(p, m):
        out = []
        for acc in accounts.get(p, []):
            if not acc.get("usable", True):
                continue
            h = headroom(acc, m, now)
            if h is not None and h < min_headroom:
                continue
            out.append((rank_key(h), acc, h))
        out.sort(key=lambda x: x[0], reverse=True)
        return out

    # 1. Same model, another account (or the same one if it has room again).
    if provider not in blocked:
        same = candidates(provider, model)
        if same:
            _, acc, h = same[0]
            return {
                "kind": "same_provider",
                "provider": provider, "account": acc["name"], "switch_account": not acc.get("active"),
                "model": model, "options": thread.get("options") or [],
                "headroom": h, "reason": f"{acc['name']} has {fmt(h)} left for {model}",
            }

    # 2. The group's model on another provider, most usage left wins.
    group = group_of(model)
    best = None
    for p in PROVIDERS:
        if p == provider or p in blocked or not catalog.get(p, {}).get("enabled"):
            continue
        m = pick_model(catalog, p, GROUPS[group][p], overrides)
        if not m:
            continue
        for key, acc, h in candidates(p, m)[:1]:
            if best is None or key > best[0]:
                best = (key, p, m, acc, h)
    if best:
        _, p, m, acc, h = best
        info = catalog[p]["models"].get(m)
        return {
            "kind": "switch_provider",
            "provider": p, "account": acc["name"], "switch_account": not acc.get("active"),
            "model": m, "options": target_options(effort, info),
            "headroom": h, "reason": f"{PROVIDER_LABEL.get(p, p)} {acc['name']} has {fmt(h)} left for {m}",
        }

    return {"kind": "wait", "reason": "no account of any provider has room for this thread's group"}


def fmt(h):
    return "unknown usage" if h is None else f"{h:.0f}%"
