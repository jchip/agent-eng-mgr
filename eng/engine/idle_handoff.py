"""Whether the handoff of a verified clear is still there for the member's next task."""
import os
import stat

from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.queue import last_task
from store.reports import messages
from store.state import value
from .member_context import file_identity

CLEARED = "Your context was cleared"
LINES = {"report": CLEARED + ". Your last report: ", "handoff": CLEARED + ". Read your handoff first: "}
PROOF = ("info", "file_identity")


def evidence(item):
    return {name: item[name] for name in PROOF}


def unproven(item):
    """An entry without what belongs to one earlier clear."""
    return {name: old for name, old in item.items() if name not in (*PROOF, "claimed")}


def refresh_handoff(db, who, item):
    """Whether the handoff of this cleared entry is unchanged and still queued. Reads only."""
    if not isinstance(item, dict) or item != (value(db, "idle_rotation") or {}).get(who):
        return False
    at, key = item.get("at"), item.get("key")
    if (item.get("phase") != "cleared" or not isinstance(at, (int, float)) or not isinstance(key, str)
            or not key.startswith(f"idle-clear {who} ")):
        return False
    n = loop_notices.by_key(db, key)
    if (not n or n["member"] != who or n["types"] != Action.CLEAR or n["typed"] != at
            or loop_notices.latest_typed(db, who, Action.CLEAR, Action.RESTART) != at
            or loop_notices.latest_typed(db, who, Action.SAVE) >= at
            or loop_activity.latest_member_work(db, who) >= at
            or (value(db, "saved") or {}).get(who, {}).get("at", 0) >= at
            or (value(db, "busy_after_idle") or {}).get(who, 0) >= at):
        return False
    queued = [text for text in messages(db, who) if text.startswith(CLEARED)]
    if any(name in item for name in PROOF):
        info, stamp = item.get("info"), item.get("file_identity")
        if not (isinstance(info, list) and len(info) == 2 and all(isinstance(x, str) for x in info)):
            return False
        kind, path = info
        if not (kind in LINES and stamp and queued and queued[-1] == LINES[kind] + path):
            return False
        try:
            return file_identity(path) == stamp
        except ValueError:     # a path that the system cannot take
            return False
    return len(queued) == 1 and _older_report(db, who, queued[0], at)


def _older_report(db, who, queued, at):
    """A clear without stored evidence counts only for the untouched report of the member's latest task."""
    task = last_task(db, who, include_side=True)
    start = loop_activity.member_start_including_answers(db, task, who) if task else None
    if start is None or loop_activity.handed_back_since(db, task, who, start):
        return False
    report = loop_activity.latest_member_report(db, task, who, start)
    if (not report or report["state"] not in ("DONE", "GO") or not isinstance(report["file"], str)
            or report["at"] >= at or queued != LINES["report"] + report["file"]):
        return False
    try:
        st = os.stat(report["file"])
    except (OSError, ValueError):
        return False
    # The change time also catches a replaced file that kept an old modification time.
    return (stat.S_ISREG(st.st_mode) and st.st_size > 0 and st.st_mtime >= start
            and max(st.st_mtime, st.st_ctime) <= at)
