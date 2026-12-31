"""Today's lead wake-ups and member token use."""
import time

from domain.usage import KINDS, day
from .cells import cells, clean, cut
from .navigation import Row

LABELS = ("in", "cached", "out")
NOTES = ("Window   the local day, from 00:00", "Unit   tokens, as the assistant counted them",
         "in includes cache writes. cached is cache reads", "+ is at least this much. ? is unknown, not zero")


def short(count):
    for size, unit in ((10**9, "G"), (10**6, "M"), (10**3, "k")):
        if count >= size:
            return f"{count / size:.1f}{unit}" if count < 10 * size else f"{count // size}{unit}"
    return str(count)


def _padded(text, width):
    text = cut(clean(text), width)
    return text + " " * (width - cells(text))


def usage_part(s, now):
    tokens, wakes = (x if x and x.get("day") == day(now) else {} for x in (s.get("token_use"), s.get("lead_wakes")))
    if not tokens and not wakes:
        return "📊", "Usage", "blue", "", []
    rows = []
    for who in s.get("leads", {}):
        got = wakes.get("leads", {}).get(who, {})
        total = sum(got.get(kind, 0) for kind in KINDS)
        parts = " · ".join(f"{kind} {got[kind]}" for kind in KINDS if got.get(kind))
        rows.append(Row([("Lead wakes ", "bold"), (f"{total:>3} ", "cyan"), (parts, "dim")], ("wake", who),
                        f"Lead wake-ups · {who}", f"Delivered today   {total}",
                        *(f"{kind}   {got.get(kind, 0)}" for kind in KINDS),
                        "Only delivered fixed lines count. Polls, aem wait and unconfirmed sends don't"))
    members = tokens.get("members", {})
    if members:
        wide = min(12, max(6, *(cells(clean(s["called"].get(who, who))) for who in members)))
        rows.append(Row([(_padded("tokens", wide), "dim"), ("".join(f"{x:>8}" for x in LABELS), "dim")],
                        ("usage", ""), "Token use", *NOTES))
    for who, got in members.items():
        name, total, why = s["called"].get(who, who), got.get("total"), got.get("why")
        more = "+" if why else ""
        numbers = [short(n) + more for n in total] if total else ["?"] * 3
        rows.append(Row([(_padded(name, wide), "bold"), ("".join(f"{x:>8}" for x in numbers), "" if total else "dim")],
                        ("usage", who), f"Token use · {name}",
                        *(f"{label}   {n:,}{more} tokens" for label, n in zip(LABELS, total or ())), why, *NOTES))
    since = time.strftime("%H:%M", time.localtime(tokens["since"])) if tokens else ""
    return "📊", "Usage", "blue", "today" + (f" · tracked since {since}" if since else ""), rows
