"""Pick from the ready queue using the current member and task policies."""
from dataclasses import dataclass
import time
from typing import Callable

from domain.queue import TaskQueue
from domain.team import called
from store import queue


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

    def reservation(self, db, cfg, who, no, my_res, reservations, states, now):
        if my_res is not None and no != my_res:
            when = self.hm(reservations.get(str(my_res), {}).get("not_before"))
            return f"reserved for task {my_res} at {when}"
        r = reservations.get(str(no), {})
        holder = r.get("member")
        if not holder or holder == who:
            return None
        if (r.get("not_before") or 0) > now:
            return f"reserved for {called(cfg, holder)}"
        if self.running(db, holder) is None and not cfg["members"].get(holder, {}).get("out"):
            state = (states or {}).get(holder)
            if state is None or (state.get("state") in ("idle", "shell")
                                 and (state.get("quota") is None or state["quota"] >= 1)):
                return f"reserved for {called(cfg, holder)}"
        return None

    def pick(self, db, cfg, who, side_only=False):
        """(the best task that fits this member or None, the reasons against the others)"""
        fits, why, aside = [], [], self.side_running(db, who)
        reservations = self.value(db, "reservations") or {}
        deferred = self.value(db, "deferred") or {}
        states = self.value(db, "states")
        my_res = next((int(tid) for tid, r in reservations.items() if r.get("member") == who), None)
        now = time.time()
        for t in queue.ready(db):
            reason = (self.blocked(db, cfg, t) or self.misfit(db, cfg, t, who)
                      or self.rest_reason(db, cfg, t, who, reservations, now))
            if not reason and t["side"] and aside:
                reason = "one side task at a time"
            if not reason and not t["side"]:
                reason = self.reservation(db, cfg, who, t["id"], my_res, reservations, states, now)
            if not reason:
                reason = self.preferred_free(db, cfg, t, states, reservations, who)
            if reason:
                why.append(f"  {t['id']}: {reason}")
            else:
                fits.append(t)
        first = [n for n, m in cfg["members"].items() if m.get("first")]
        takes = cfg["members"][who].get("takes_first", ())
        leave = {t["id"] for t in fits if who not in first and t["level"] not in takes
                 and any(self.misfit(db, cfg, t, n) is None for n in first)}
        return TaskQueue.pick_for(fits, cfg, who, deferred, leave, side_only), why
