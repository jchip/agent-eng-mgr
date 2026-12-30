"""Decide whether a member's current session has done real work."""
import time

from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.state import value

KEY = "session_work"
WORKED = 64         # session IDs kept, because a resumed or reassigned session keeps its context
START_JITTER = 2    # a start time derived from a process age can move by a second


def _saved(db):
    return value(db, KEY) or {"members": {}, "worked": []}


def _rotation(db, who):
    return (value(db, "idle_rotation") or {}).get(who, {})


def _verified_reset(db, who):
    """The last reset confirmed without a session ID: a completed restart, or a clear whose effect was measured."""
    rotation = _rotation(db, who)
    epoch = rotation["epoch"] if rotation.get("phase") == "cleared" and rotation.get("key") else 0
    return max(epoch, loop_notices.latest_typed(db, who, Action.RESTART),
               (value(db, "clear_contexts") or {}).get(who, {}).get("confirmed", 0))


def _clear_sent(db, who):
    """The last clear that was sent. A changed session ID confirms it."""
    rotation = _rotation(db, who)
    return max(loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART),
               rotation["at"] if rotation.get("phase") == "clearing" else 0)


def _resolve(db, who, s, item, now):
    """Move the session boundary only on a verified change. Work after floor but before start is ambiguous."""
    sid, begun = s.get("session"), s.get("session_started_at")
    begun = min(begun, now) if type(begun) in (int, float) else None
    boundary = None
    if "start" not in item:                             # work from before the first observation counts
        first = _verified_reset(db, who)
        if begun is not None:
            first = begun if sid else max(begun, first)
        boundary = first, first, begun is not None
    elif (sid and item["session"] and sid != item["session"]) or (s.get("agent") and s["agent"] != item["agent"]):
        sent = _clear_sent(db, who)
        at = begun if begun is not None else sent if sent >= item["seen"] else None
        boundary = (item["seen"], now, False) if at is None else (at, at, True)
    elif sid:
        if begun is not None and not item["known"]:
            boundary = begun, begun, True
    elif not item["session"]:
        at = max(_verified_reset(db, who), begun if begun is not None and begun > item["start"] + START_JITTER else 0)
        if at > item["start"]:
            boundary = at, at, True
    if boundary:
        floor, start, known = boundary
        item = dict(work=item.get("work", 0), floor=floor, start=start, known=known, seen=now, prompted=False,
                    session=None, agent=s.get("agent"))
    return {**item, "session": sid or item["session"]}


def _verdict(db, who, s, item, worked):
    if s.get("user_prompt") is True or item["prompted"] or item["session"] in worked:
        return False
    work = max(item["work"], loop_activity.latest_member_work(db, who))
    if work and work >= item["start"]:
        return False
    if work > item["floor"] or s.get("user_prompt") is not False or (item["session"] and not s.get("session")):
        return None
    return True


def fresh(db, who, s):
    """True without real work in this session, False with it, None when that is unknown."""
    saved = _saved(db)
    item = _resolve(db, who, s, saved["members"].get(who, {}), time.time())
    return _verdict(db, who, s, item, saved["worked"])


def worked(db, who):
    """Record that eng gave this member a task, new or already running."""
    saved = _saved(db)
    saved["members"][who] = {**saved["members"].get(who, {}), "work": time.time()}
    value(db, KEY, saved)


def observe(db, states, now):
    """Keep the evidence of this round. Prompts themselves never reach the runtime state."""
    saved = _saved(db)
    for who, s in states.items():
        if type(s.get("user_prompt")) is not bool:
            s.pop("user_prompt", None)
        item = _resolve(db, who, s, saved["members"].get(who, {}), now)
        if s.get("session") == item["session"]:
            item["seen"] = now
        item["prompted"] = item["prompted"] or s.get("user_prompt") is True
        saved["members"][who] = item
        if item["session"] and item["session"] not in saved["worked"] and _verdict(db, who, s, item, ()) is False:
            saved["worked"] = [*saved["worked"], item["session"]][-WORKED:]
    value(db, KEY, saved)
