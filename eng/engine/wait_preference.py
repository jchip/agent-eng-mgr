"""A member's choice to skip /compact during one wait. It ends with that wait and never becomes a setting."""
from domain.errors import No
from store.db import get
from store.loop_activity import latest_outcome, latest_start_entry
from store.loop_tasks import waits_with
from store.state import value

STATE = "wait_no_compact"      # {task: {member, start, report or until}}: exactly one wait of one run


def _start(db, task):
    entry = latest_start_entry(db, task)
    return entry["id"] if entry else None


def _open(db, task, item):
    """Whether the wait that this choice was made for still goes on."""
    row = get(db, task)
    if row["member"] != item["member"] or _start(db, task) != item["start"]:
        return False
    if "until" in item:
        wait = (value(db, "untils") or {}).get(str(task)) or {}
        return row["state"] == "RUNNING" and wait.get("id") == item["until"] and not wait.get("ended")
    last = latest_outcome(db, task)
    return last["id"] == item["report"] and (waits_with(db, task, item["member"])
                                             or (last["state"], row["state"]) == ("WAIT", "READY"))


def record(db, who, task, **wait):
    """Keep the choice for the wait just stored, named by report=ID or until=ID, in the caller's transaction."""
    item = dict(member=who, start=_start(db, task), **wait)
    if not _open(db, task, item):
        raise No(f"--no-compact needs a wait, and task {task} does not wait now. Run it again without --no-compact")
    kept = {no: old for no, old in (value(db, STATE) or {}).items() if _open(db, int(no), old)}
    value(db, STATE, {**kept, str(task): item})
    return "AEM won't compact your context during this wait"


def skip(db, who, task):
    """True while this member's current wait on the task is opted out. With task None, any current wait of the member."""
    return any(item["member"] == who and task in (None, int(no)) and _open(db, int(no), item)
               for no, item in (value(db, STATE) or {}).items())
