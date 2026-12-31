"""One Members row per agy account: both limits, the weekly reset and an estimate of when the week runs out."""
from .cells import ago, clean
from .navigation import Row
from .timers import stamp

HOURS, WEEK = 5 * 3600, 7 * 86400


def _number(value):
    return value if type(value) in (int, float) else None


def _limit(quota, name, span, now):
    """What is left and when it resets. A reading from before a reset says nothing about now."""
    left, reset, at = (_number(quota.get(key)) for key in (name, name + "_reset", "at"))
    if reset is not None and not reset <= now + span:
        reset = None
    ends = reset if reset is not None else at + span if at is not None else None
    if ends is not None and ends <= now:
        return None, None
    return left if left is not None and 0 <= left <= 100 else None, reset


def runs_out(left, reset, at, now):
    """When the week is used up at the average pace since its reset, if that is before the next one."""
    start = reset - WEEK if reset is not None else None
    if not left or left >= 100 or start is None or _number(at) is None or not start < at <= now:
        return None
    end = at + left * (at - start) / (100 - left)
    return end if end < reset else None


def _percent(left):
    return "-" if left is None else "<1%" if 0 < left < 1 else f"{left:.0f}%"


def _row(key, quota, names, now, width):
    five, five_reset = _limit(quota, "five", HOURS, now)
    week, reset = _limit(quota, "weekly", WEEK, now)
    at = _number(quota.get("at"))
    end = runs_out(week, reset, at, now)
    wide = width >= 60
    warning = estimate = ""
    if week == 0:
        warning = "week is empty" if wide else "empty"
    elif end:
        when = f"in ~{ago(end - now)}" if end > now else "about now"
        warning = f"runs out {when}" if wide else "out " + when.removeprefix("in ")
        estimate = (f"Estimate   {_percent(100 - week)} used in {ago(at - reset + WEEK)} since the weekly reset. "
                    f"At this average pace it runs out about {stamp(end)}, {ago(reset - end)} before the next reset")
    who = ", ".join(clean(name) for name in names)
    parts = [("🚨 " if warning else "📊 ", ""), ("Gemini " if wide else "", "dim"), (f"5h {_percent(five)} ", ""),
             (f"{'week' if wide else 'wk'} {_percent(week)} ", "red" if warning else ""),
             (f"reset {ago(reset - now)} " if reset is not None else "", "dim"),
             (warning + " " if warning else "", "red"), (who if wide else "", "dim")]
    return bool(warning), Row(
        parts, key, "Gemini limits", f"Used by   {who}", f"5h left   {_percent(five)}",
        f"5h reset   {stamp(five_reset)}" if five_reset is not None else "", f"Weekly left   {_percent(week)}",
        f"Weekly reset   {stamp(reset)}" if reset is not None else "", warning, estimate,
        f"Last reading   {ago(now - at)} ago" if at is not None and at <= now else "")


def quota_rows(readings, now, width):
    """Rows by the first (key, name, seen) of each account, and whether one warns. Unknown accounts stay apart."""
    accounts = {}
    for key, name, seen in readings:
        quota = seen.get("agy_quota")
        if isinstance(quota, dict) and any(_number(quota.get(limit)) is not None for limit in ("five", "weekly")):
            account = quota.get("account")
            accounts.setdefault(("account", account) if account else ("alone", key), []).append((key, name, quota))
    rows, warns = {}, False
    for users in accounts.values():
        key = users[0][0]
        newest = max((quota for _, _, quota in users),
                     key=lambda quota: at if (at := _number(quota.get("at"))) is not None else float("-inf"))
        warning, rows[key] = _row(("agy_quota", key), newest, [name for _, name, _ in users], now, width)
        rows[key].targets = [(key, name) for key, name, _ in users]
        warns = warns or warning
    return rows, warns
