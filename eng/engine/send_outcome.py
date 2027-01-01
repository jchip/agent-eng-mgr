"""Reconcile the durable result of a guarded send."""
import time

from domain.values import ActionKind as Action
from store import loop_notices
from store.state import value
from . import idle_rotation, remote_members, side_wait, undelivered


def finish(db, job, result, now, typed_acts, flow, keep, *, armed=False):
    n = dict(job["notice"])
    who, key = job["who"], job["key"]
    waiting_side = key.startswith(side_wait.PREFIX)
    retried = undelivered.retried(n, flow.timed_wake)
    ok, detail = result
    if remote_members.release_withdrawn(db, n, detail, retried):
        return
    proven_unsent = ok is None or isinstance(detail, (undelivered.Refusal, remote_members.Withdrawn))
    if (armed and proven_unsent) or (not armed and retried and not ok and "remote" not in job):
        loop_notices.mark_typed(db, n["id"], None)
    if retried and isinstance(detail, undelivered.Refusal):
        undelivered.refuse(db, n, job["text"], detail, keep, now)
    elif ok is None and waiting_side:
        side_wait.release(db, key)
    elif ok is None and n["types"] == Action.COMPACT:
        loop_notices.mark_typed(db, n["id"], None)
    elif ok is None:
        wakes = value(db, "timed_wakes") or {}
        if who in wakes and wakes[who] is None:
            value(db, "timed_wakes", {**wakes, who: key})
    elif key.startswith(idle_rotation.CLEAR):
        _finish_rotation(db, job, n, flow, ok, typed_acts)
    elif ok:
        loop_notices.settle(db, undelivered.REFUSED, time.time(), key=key)
        flow.record(db, n, job.get("clear_info"), job.get("defer_timer"))
        if typed_acts is not None:
            typed_acts.append(n)
        try:
            flow.log_delivery(n)
        except OSError:
            pass
    else:
        command = " ".join(job["cmd"]) if n["types"] == Action.RESTART else job["text"]
        undelivered.fail(db, n, command, detail, keep, now)

def _finish_rotation(db, job, n, flow, ok, typed_acts):
    who, attempt = job["who"], job["rotation"]
    if idle_rotation.entry(db, who) != attempt:
        return
    if not ok:
        if job["managed"][1].get("agent") == "codex" and attempt["info"][0] == "report":
            return  # Keep the claim fenced while the loop looks for a verified replacement.
        idle_rotation.blocked(db, who, attempt, "the reset command did not verify a context reset", time.time())
        return
    state = {**job["managed"][2], "session": None}      # seen before the reset, so its session is over
    result = idle_rotation.verified(db, who, attempt, state, time.time(), n, flow.clear, flow.team)
    if result["phase"] == "cleared":
        if typed_acts is not None:
            typed_acts.append(n)
        try:
            flow.log_delivery(n)
        except OSError:
            pass
