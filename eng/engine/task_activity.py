"""Track which running task has evidence of work across loop rounds."""
import time

from store import loop_activity, loop_tasks
from store.state import value

KEY = "task_activity"


def waiting(db, who, state, now):
    """A member can also wait on a timer or with the lead's permission."""
    allowed = (value(db, "idle_ok") or {}).get(who, {})
    return (allowed.get("until", 0) > now or (state.get("timer_end") or 0) > now
            or (state.get("state") == "waiting" and not state.get("dialog") and not state.get("draft")))


def resume_first(db, side, candidate):
    if not side or side["priority"] > candidate["priority"]:
        return False
    wait = (value(db, "untils") or {}).get(str(side["id"]))
    if wait and not wait.get("ended"):
        return False
    who = side["member"]
    return not waiting(db, who, (value(db, "states") or {}).get(who, {}), time.time())


def start_id(db, no):
    row = loop_activity.latest_start_entry(db, no)
    return row["id"] if row else 0


def picked(db, who, no):
    saved = value(db, KEY) or {}
    for item in saved.values():
        if item["member"] == who:
            item["focus"] = False
    saved[str(no)] = dict(member=who, start=start_id(db, no), focus=True, since=time.time())
    value(db, KEY, saved)


def pause(db, who):
    """An approved wait ends observation even if it starts and ends between rounds."""
    saved = value(db, KEY) or {}
    active = {k: item for k, item in saved.items() if item["member"] != who}
    if active != saved:
        value(db, KEY, active)


def warnings(db):
    waits = value(db, "untils") or {}
    return {int(k) for k, item in (value(db, KEY) or {}).items()
            if item.get("warned") and (k not in waits or waits[k].get("ended"))
            and item["start"] == start_id(db, int(k))}


def observe(db, states, now, tell):
    saved, current = value(db, KEY) or {}, {}
    waits = value(db, "untils") or {}
    # A pending wake has no pickup yet. Credit busy time to just one handed-out task.
    focus = {}
    for t in loop_tasks.running_tasks(db):
        no, who = t["id"], t["member"]
        key = str(no)
        wait = waits.get(key)
        if (wait and not wait.get("ended")) or waiting(db, who, states.get(who, {}), now):
            continue
        start = start_id(db, no)
        item = saved.get(key, {}).copy()
        if item.get("start") != start or item.get("member") != who:
            item = dict(start=start, member=who)
        current[key] = item
        if not wait and (who not in focus or item.get("focus") or
                         (not t["side"] and not current[focus[who]].get("focus"))):
            focus[who] = key
    for key, item in current.items():
        no, who = int(key), item["member"]
        state = states.get(who, {}).get("state")
        if state in ("busy", "shell") and focus.get(who) == key:
            item.pop("since", None)
            item.pop("warned", None)
            continue
        since = item.setdefault("since", now)
        report = loop_activity.latest_member_report(db, no, who, since)
        since = max(since, report["at"] if report else since, waits.get(key, {}).get("ended_at") or since)
        item["since"] = since
        if now - since < 600:
            item.pop("warned", None)
        elif not item.get("warned"):
            item["warned"] = True
            tell("NOW", f"unattended {no} {since}", who, no,
                 "nobody is working on this RUNNING task. No activity for 10 minutes. Resume or reassign it.")
    if current != saved:
        value(db, KEY, current)
