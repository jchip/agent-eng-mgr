"""One Members row per agy account: both limits, the weekly reset and an estimate of when the week runs out."""
from domain.agy_quota import WEEK, accounts, limit, observed, runs_out
from .cells import ago, clean
from .navigation import Row
from .timers import stamp

def _percent(left):
    return "-" if left is None else "<1%" if 0 < left < 1 else f"{left:.0f}%"


def _row(key, quota, names, now, width):
    five, five_reset = limit(quota, "five", now)
    week, reset = limit(quota, "weekly", now)
    at = observed(quota, "weekly")
    end = runs_out(quota, now)
    wide = width >= 60
    warning = estimate = ""
    if week == 0 and at is not None:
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
    last = quota.get("at")
    return bool(warning), Row(
        parts, key, "Gemini limits", f"Used by   {who}", f"5h left   {_percent(five)}",
        f"5h reset   {stamp(five_reset)}" if five_reset is not None else "", f"Weekly left   {_percent(week)}",
        f"Weekly reset   {stamp(reset)}" if reset is not None else "", warning, estimate,
        f"Last reading   {ago(now - last)} ago" if last is not None else "")


def quota_rows(readings, now, width):
    """Rows by the first (key, name, seen) of each account, and whether one warns. Unknown accounts stay apart."""
    names = {key: name for key, name, _ in readings}
    rows, warns = {}, False
    for users, quota in accounts(((key, seen.get("agy_quota")) for key, _, seen in readings), now):
        key = users[0]
        warning, rows[key] = _row(("agy_quota", key), quota, [names[user] for user in users], now, width)
        rows[key].targets = [(user, names[user]) for user in users]
        warns = warns or warning
    return rows, warns
