"""Pick from the ready queue using the current member and task policies."""
from dataclasses import dataclass
import time
from typing import Callable

from domain.queue import TaskQueue
from domain.team import called
from store import assignment, queue
from . import ready_assignment, task_activity


@dataclass(frozen=True)
class Picker:
    value: Callable
    hm: Callable
    running: Callable
    side_running: Callable
    blocked: Callable
    misfit: Callable
    rest_reason: Callable
    preferred_free: Callable
    assignment_grace: int

    def reservation(self, db, cfg, who, no, my_res, reservations, states, now, exhausted=()):
        if my_res is not None and no != my_res:
            when = self.hm(reservations.get(str(my_res), {}).get("not_before"))
            return f"reserved for task {my_res} at {when}"
        r = reservations.get(str(no), {})
        holder = r.get("member")
        if not holder or holder == who:
            return None
        if (r.get("not_before") or 0) > now:
            return f"reserved for {called(cfg, holder)}"
        if holder not in exhausted and self.running(db, holder) is None and not cfg["members"].get(holder, {}).get("out"):
            state = (states or {}).get(holder)
            if state is None or (state.get("state") in ("idle", "shell")
                                 and (state.get("quota") is None or state["quota"] >= 1)):
                return f"reserved for {called(cfg, holder)}"
        return None

    def reason(self, db, cfg, who, t, aside, my_res, reservations, states, now, *, check_return=True, exhausted=()):
        reason = (self.blocked(db, cfg, t) or self.misfit(db, cfg, t, who, check_return=check_return)
                  or self.rest_reason(db, cfg, t, who, reservations, now))
        if not reason and t["side"] and aside:
            return "one side task at a time"
        if not reason and not t["side"]:
            if task_activity.resume_first(db, aside, t):
                return f"resume side task {aside['id']} first"
            return self.reservation(db, cfg, who, t["id"], my_res, reservations, states, now, exhausted)
        return reason

    def options(self, db, cfg, who, side_only=False, *, assigned=None, prefer=True, tasks=None, quota=None):
        fits, why, aside = [], [], self.side_running(db, who)
        reservations = self.value(db, "reservations") or {}
        deferred = self.value(db, "deferred") or {}
        states = self.value(db, "states")
        now = time.time()
        if quota is None:
            quota = ready_assignment.quota_status(db, cfg, states, now)
        exhausted, _ = quota
        if assigned and states is not None:
            states = {w: s for w, s in states.items() if w == who or w not in assigned}
        others = {t["id"]: w for w, t in (assigned or {}).items() if w != who}
        mine = (assigned or {}).get(who)
        my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
        for t in queue.ready(db) if tasks is None else tasks:
            reason = self.reason(db, cfg, who, t, aside, my_res, reservations, states, now, exhausted=exhausted)
            if not reason and who in exhausted and (mine is None or t["id"] != mine["id"]):
                reason = "Gemini quota exhausted"
            if not reason and t["id"] in others:
                reason = f"left for {called(cfg, others[t['id']])} (assigned)"
            if not reason and prefer and (mine is None or t["id"] != mine["id"]):
                reason = self.preferred_free(db, cfg, t, states, reservations, who, quota=quota)
            if reason:
                why.append(f"  {t['id']}: {reason}")
            else:
                fits.append(t)
        first = [n for n, m in cfg["members"].items() if m.get("first")]
        takes = cfg["members"][who].get("takes_first", ())
        leave = {t["id"] for t in fits if who not in first and t["level"] not in takes
                 and any(self.misfit(db, cfg, t, n) is None for n in first)}
        ordered = TaskQueue.ordered(fits, cfg, who, deferred, leave, side_only, assignment.order(db))
        if mine is not None:
            ordered.sort(key=lambda t: t["id"] != mine["id"])
        return ordered, why

    def pick(self, db, cfg, who, side_only=False, *, handouts=True, assignment_only=False):
        """The best fitting task and the reasons against the others."""
        assigned = ready_assignment.current(self, db, cfg) if handouts else None
        if assignment_only:
            return (assigned or {}).get(who), []
        options, why = self.options(db, cfg, who, side_only, assigned=assigned)
        return (options[0] if options else None), why
