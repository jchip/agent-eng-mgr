"""Lead replies and transfers of waiting tasks."""

from domain.errors import No
from domain.team import called, lead_only
from store import assignment, reports
from store.db import get, note, put
from store.queue import running, side_running
from store.reports import message
from store.state import value


def pending_red_keep(red_keep_label, /, db, t):
    if t["state"] != "RUNNING" or t["hold"] or not t["member"]:
        return False
    latest = reports.latest(db, t["id"])
    if not latest or latest["state"] != "RED_KEEP" or latest["member"] != t["member"]:
        return False
    # Log order distinguishes a restart even when its timestamp equals the report's.
    act = f"{red_keep_label}: {latest['line']}"
    return reports.since_start(db, t["id"], act)


def answer(team, data, checked, pending_red_keep, store, answered_own_task, misfit, blocked, member_free,
           not_for, held, free_hint, observed_busy, start, /, who, no, text, file="", *, to=None):
    """Resume with the current member or hand the task directly to the named member."""
    cfg = team()
    lead_only(cfg, who, "answer")
    text, file = checked(text, file)
    with data() as db:
        t = get(db, no)
        if to is None and pending_red_keep(db, t):
            store(db, no, "ANSWER_KEEP", who, text, file)
            reply = f"Lead's answer to task {no}: {text}" + (f" ({file})" if file else "")
            message(db, t["member"], reply)
            return f"stored. Task {no} keeps running with {called(cfg, t['member'])}"
        queued = to is not None and t["state"] == "READY" and answered_own_task(db, t, t["member"])
        if (t["state"] not in ("WAITS", "RED") and not queued) or t["hold"] or not t["member"]:
            raise No(f"nobody waits for an answer to task {no}: it is {t['state']}")
        old = target = t["member"]
        if to is not None:
            target = reassignment_target(misfit, db, cfg, t, no, to)
        store(db, no, "ANSWER", who, text, file)
        put(db, no, state="READY", note="", member=target)
        t = get(db, no)
        if to is not None:
            check_transfer(blocked, member_free, db, cfg, t, no, target)
            if target != old:
                message(db, old, f"STOPPED: task {no} was handed to {called(cfg, target)}. Don't go on with it")
                note(db, who, no, f"handed over from {called(cfg, old)} to {called(cfg, target)}")
        else:
            busy = side_running if t["side"] else running
            if why := not_for(db, cfg, t, target):
                if machines := held(db, no):
                    raise No(f"{why}. To free its machines: {free_hint(who, machines)}")
                put(db, no, member=None)
                return f"stored. Task {no} is READY for another member: {why}"
            if (cfg["members"][target].get("out") or busy(db, target) or blocked(db, cfg, t)
                    or observed_busy(db, target)):
                assignment.mark_return(db, no, target)
                return f"stored. Task {no} comes first at {called(cfg, target)}'s next: eng next"
        start(db, cfg, t, target)
        note(db, target, no, "answer started")
        verb = "runs again" if target == old else "runs"
        return f"stored. Task {no} {verb} with {called(cfg, target)}"


def reassignment_target(misfit, db, cfg, t, no, to):
    target = to if to in cfg["members"] else next((i for i, m in cfg["members"].items() if m["name"] == to), None)
    if target is None:
        raise No(f"unknown member for --to: {to}")
    if why := misfit(db, cfg, dict(t, member=None), target):
        raise No(f"task {no} cannot go to {called(cfg, target)}: {why}")
    return target


def check_transfer(blocked, member_free, db, cfg, t, no, target):
    why = blocked(db, cfg, t)
    reservations = value(db, "reservations") or {}
    if not why and not member_free(db, cfg, target, t, None, reservations):
        why = "the member is not free for this task"
    if why:
        raise No(f"task {no} cannot go to {called(cfg, target)}: {why}")
