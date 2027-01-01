"""Assess an observed idle episode without reading clocks, tasks or storage."""

from .assistants import profile
from .values import ActionKind as Action

DEFAULT_TOKENS = 50_000
WARNING_SECONDS = 600
WAIT_COMPACT = "wait-compact "


def group_idle_limit(cfg, who, default=DEFAULT_TOKENS):
    group = cfg["members"][who]["group"]
    return cfg.get("limits", {}).get("idle_context", {}).get(group, default)


def group_warning_limit(cfg, who):
    """Tokens that raise a warning. Clearing and typing guards keep the group's idle_context."""
    group = cfg["members"][who]["group"]
    return cfg.get("limits", {}).get("idle_warning", {}).get(group, group_idle_limit(cfg, who))


def group_cache_ttl(cfg, who):
    """Configured lifetime in seconds, independent of any agent defaults."""
    group = cfg["members"][who]["group"]
    minutes = cfg.get("limits", {}).get("cache_minutes", {}).get(group)
    return minutes * 60 if minutes is not None else None


def deadline(cfg, who, state):
    """Prefer the earlier deadline, retaining the evidence behind it."""
    since, observed = state.get("since"), state.get("cache_ends")
    ttl = group_cache_ttl(cfg, who)
    if ttl is None:
        ttl = profile(state.get("agent") or cfg["members"][who].get("agent")).cache_seconds
    if ttl is not None and since is not None:
        estimate = since + ttl
        if observed is None or estimate < observed:
            return estimate, "estimated"
    return (observed, "observed") if observed is not None else (None, "unknown")


def cache_left(cfg, who, s, now):
    end, _ = deadline(cfg, who, s)
    return end - now if end is not None else None


def large_context(cfg, who, state, limit=group_idle_limit):
    tokens = None if state.get("context_unknown") else state.get("used") or None
    agent = profile(state.get("agent") or cfg["members"][who].get("agent"))
    left = state.get("context_left") if agent.percent else None
    percent = 100 - left if type(left) is int and 0 <= left <= 100 else None
    group = cfg["members"][who]["group"]
    threshold = cfg.get("limits", {}).get("idle_context_percent", {}).get(group, 30)
    if (tokens or 0) >= limit(cfg, who) or (percent or 0) >= threshold:
        return tokens, percent


def compact_gap(m):
    """The settings that a member with its own commands lacks for /compact in a wait, or None. Without agent AEM can't tell what it is."""
    unnamed = "agent" not in m and bool(m.get("state") or m.get("send"))
    if "remote" in m or not (unnamed or profile(m.get("agent")).external):
        return None
    missing = ['agent (such as "agy")'] * unnamed + [k for k in ("manage_context", "send", "answer_send") if not m.get(k)]
    return "it needs " + ", ".join(missing) if missing else None


def compact_notes(cfg):
    """Managed members whose settings still keep /compact from their waits. For whoever changes the settings."""
    return [f"NOTE: AEM can't compact {who} during its waits: {gap}" for who, m in cfg["members"].items()
            if m.get("manage_context") and (gap := compact_gap(m))]


def request_deadline(cfg, who, state, what, key):
    """Limit automatic maintenance and idle reminders. Real assignments and results keep their own guards."""
    if what == Action.COMPACT and key.startswith(WAIT_COMPACT) and cfg["members"][who].get("agent") == "agy":
        return None         # the wait policy decides. In a declared wait a late compact still makes the next turns cheaper
    if what == Action.COMPACT and key.startswith(WAIT_COMPACT) and state.get("idle_since_estimated"):
        # The wait policy checks its own start time. The idle estimate may predate the wait.
        return state.get("cache_ends")
    if what in (Action.SAVE, Action.COMPACT) or (key.startswith("remind ") and large_context(cfg, who, state)):
        return deadline(cfg, who, state)[0]


def assess(cfg, who, state, now, *, command=None):
    """Assess idle context or a verified command wait with its own start, threshold and deadline."""
    member = cfg["members"].get(who)
    if not member or member.get("out") or not state or (not command and (state.get("state") != "idle" or state.get("draft"))):
        return None
    since = command[0] if command else state.get("since")
    metrics = large_context(cfg, who, state, group_warning_limit)
    if since is None or since > now or not metrics:
        return None
    tokens, percent = metrics
    idle = int(now - since)
    if command:
        _, due, end, observed_end = command
        source = "observed" if end in (observed_end, state.get("cache_ends")) else "estimated"
    else:
        end, source = deadline(cfg, who, state)
    if end is None:
        risk, warn = "unknown", idle >= WARNING_SECONDS
    else:
        warn = now >= due if command else end - now <= min(WARNING_SECONDS, (end - since) / 2)
        risk = "expired" if end <= now else "expiring" if warn else "warm"
    size = []
    if tokens:
        size.append(f"{tokens:,} tokens")
    if percent is not None:
        size.append(f"{percent}% used")
    duration = f"{idle // 60} min" if idle >= 60 else f"{idle}s"
    if command:
        message = f"Large context ({', '.join(size)}) during command wait for {duration}. "
    else:
        message = f"Large idle context ({', '.join(size)}), idle {duration}. "
    return dict(tokens=tokens, percent_used=percent, idle_seconds=idle, source=source,
                risk=risk, warn=warn, message=message + advice(source, risk))


def advice(source, risk):
    if risk == "unknown":
        return "Cache expiry unknown. Resume may be costly. Prefer a fresh session with an existing handoff."
    if risk == "expired":
        return f"Cache expired ({source}). Resume may be costly. Use a fresh session with an existing handoff."
    if risk == "expiring":
        return f"Cache expiring soon ({source})."
    return f"Cache still warm ({source})."
