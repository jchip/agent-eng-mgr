"""Interpret Gemini quota windows and combine observations of a shared account."""

HOURS, WEEK = 5 * 3600, 7 * 86400
WINDOWS = {"five": HOURS, "weekly": WEEK}


def number(value):
    return value if type(value) in (int, float) and -float("inf") < value < float("inf") else None


def observed(quota, name):
    return number(quota.get(name + "_at", quota.get("at")))


def limit(quota, name, now):
    """Return the display value and reset. A reading from before a reset says nothing about now."""
    span = WINDOWS[name]
    left, reset, at = number(quota.get(name)), number(quota.get(name + "_reset")), observed(quota, name)
    if reset is not None and reset > now + span:
        reset = None
    ends = reset if reset is not None else at + span if at is not None else None
    if ((ends is not None and ends <= now) or (at is not None and not 0 <= at <= now)
            or (reset is not None and at is not None and at < reset - span)):
        return None, None
    return left if left is not None and 0 <= left <= 100 else None, reset


def runs_out(quota, now):
    """Forecast exhaustion at the average rate since the start of the current week."""
    left, reset = limit(quota, "weekly", now)
    at = observed(quota, "weekly")
    if not left or left >= 100 or reset is None or at is None or not reset - WEEK < at <= now:
        return None
    end = at + left * (at - reset + WEEK) / (100 - left)
    return end if end < reset else None


def exhausted(quota, now):
    return any(observed(quota, name) is not None and limit(quota, name, now)[0] == 0 for name in WINDOWS)


def newest(readings, now):
    """Use the latest reported value of each window, including independently reported resets."""
    result = {}
    for name in WINDOWS:
        reported = [q for q in readings if number(q.get(name)) is not None
                    and ((at := observed(q, name)) is None or 0 <= at <= now)]
        if not reported:
            continue
        known = [q for q in reported if 0 <= q[name] <= 100]
        q = max(known or reported, key=lambda q: (observed(q, name) is not None, observed(q, name) or 0))
        result.update({name: q[name], name + "_at": observed(q, name), name + "_reset": q.get(name + "_reset")})
    stamps = [at for name in WINDOWS if (at := observed(result, name)) is not None]
    if stamps:
        result["at"] = max(stamps)
    return result


def retain(state, previous, scope, now):
    """Keep observations while the same member remains in its verified pane."""
    current, prior = state.get("agy_quota"), previous.get("agy_quota")
    if prior and previous.get("_agy_quota_scope") == scope:
        if current is None:
            state["agy_quota"] = prior
        elif current.get("account") == prior.get("account"):
            state["agy_quota"] = {**current, **newest([current, prior], now)}
    if "agy_quota" in state:
        state["_agy_quota_scope"] = scope


def accounts(readings, now):
    """Group declared accounts. Anonymous readings belong only to their own pane."""
    groups = {}
    for key, quota in readings:
        if isinstance(quota, dict):
            account = quota.get("account")
            group = ("account", account) if isinstance(account, str) and account else ("alone", key)
            groups.setdefault(group, []).append((key, quota))
    for group in groups.values():
        readings = [q for _, q in group]
        if any(number(q.get(name)) is not None for q in readings for name in WINDOWS):
            yield [key for key, _ in group], newest(readings, now)
