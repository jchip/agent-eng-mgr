"""One early warning when a verified lead has little context left. The idle cache alert is separate."""
import uuid

from domain.notice import notice
from store import loop_notices, notices
from store.state import read, value

LOW = 20
RECOVERED = 25              # a reading that moves around the limit is still the same warning
STATE = "lead_low_context"


def _left(seen):
    """Only a percentage that the assistant itself shows. A missing one says nothing."""
    left = seen.get("context_left") if seen and seen.get("state") in ("idle", "busy") else None
    return left if type(left) is int and 0 <= left <= 100 else None


def _pane(cfg, who):
    return cfg["meta"].get("lead_panes", {}).get(who) if who in cfg["meta"].get("lead", ()) else None


def track(db, cfg, readings, now):
    """Warn once per lead and session. The normal notice wake delivers it when a lead is idle."""
    if read(db, "mode") != "live":
        return
    before = read(db, STATE) or {}
    low = {}
    for who in {**before, **readings}:
        item, seen, pane = before.get(who), readings.get(who), _pane(cfg, who)
        if not pane:
            continue
        if item and (item["pin"][1] != pane or (seen and seen["pin"] != item["pin"])):
            item = None
        left = _left(seen)
        if item and left is not None:
            item = dict(item, left=left) if left < RECOVERED else None
        elif left is not None and left <= LOW:
            item = dict(pin=seen["pin"], left=left, key=f"lead context {who} {uuid.uuid4().hex}")
            text = (f"{who}: only {left}% of the context is left. Finish the current step and save the open work. "
                    "Then compact, or continue in a fresh session with a handoff.")
            loop_notices.insert(db, now, notice("NOW", item["key"], None, None, text, "lead"))
        if item:
            low[who] = item
    for who, item in before.items():
        if low.get(who, {}).get("key") != item["key"]:
            notices.retire_key(db, item["key"], now)
    if low != before:
        value(db, STATE, low)


def visible(db, cfg):
    """{lead: percent left} for the dashboard, also after the lead read the notice."""
    if read(db, "mode") != "live":
        return {}
    return {who: item["left"] for who, item in (read(db, STATE) or {}).items() if item["pin"][1] == _pane(cfg, who)}
