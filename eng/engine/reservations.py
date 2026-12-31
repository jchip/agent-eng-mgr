"""Retain, select and notify reservations for upcoming tasks."""
from dataclasses import dataclass
import os
from typing import Callable

from domain.member import rank_order
from domain.team import called
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running
from store.state import value
from . import ready_assignment
from store.tasks import names


def _busy_score(db, w, now):
    mine = running(db, w)
    started = loop_activity.latest_start(db, mine["id"])
    has_report = any(r["file"] and os.path.isfile(r["file"]) and os.path.getsize(r["file"]) > 0
                     for r in loop_activity.report_files_since(db, mine["id"], started))
    remaining = (mine["due"] - now) if mine["due"] else float("inf")
    return not has_report, remaining, -mine["priority"], w


@dataclass(frozen=True)
class Reservations:
    blocked: Callable
    eligible: Callable
    rest_until: Callable
    member_free: Callable
    never_type: Callable
    external: Callable
    uses_send: Callable
    describe_line: Callable
    hm: Callable
    prepare_minutes: int

    def prepare(self, db, cfg, states, now, tell):
        """1b: 2-5 min before a timed READY task, reserve a fitting member (prefer previous/free, else lowest-cost busy)."""
        prep_sec = cfg.get("limits", {}).get("prepare_minutes", self.prepare_minutes) * 60
        is_live = value(db, "mode") == "live"
        orig = value(db, "reservations") or {}
        res = {k: dict(v) for k, v in orig.items()}
        # Drop stale reservations.
        for tid_s in list(res):
            r = res[tid_s]
            who = r.get("member")
            row = loop_tasks.find(db, int(tid_s))
            if (not row or row["state"] != "READY" or not row["not_before"]
                    or row["not_before"] > now + prep_sec
                    or self.blocked(db, cfg, row)
                    or not self.eligible(db, cfg, states, row, who)):
                res.pop(tid_s, None)
            else:
                r["not_before"] = row["not_before"]
        # Find timed READY tasks within prepare window.
        timed = loop_tasks.timed_ready(db, now + prep_sec, main_only=True)
        deferred = value(db, "deferred") or {}
        exhausted, _ = ready_assignment.quota_status(db, cfg, states, now)
        for t in timed:
            tid_s = str(t["id"])
            if self.blocked(db, cfg, t):
                continue
            if tid_s not in res:
                chosen = self.choose(db, cfg, states, t, now, res, (deferred.get(tid_s) or {}).get("prefer"), exhausted)
                if chosen:
                    res[tid_s] = {"member": chosen, "not_before": t["not_before"], "at": now, "warned_late": False}
        self.notify(db, cfg, states, now, tell, {tid: r for tid, r in res.items() if r["member"] not in exhausted})
        if is_live and res != orig:
            value(db, "reservations", res)


    def choose(self, db, cfg, states, t, now, res, prefer, exhausted=()):
        taken = {r["member"] for r in res.values()}.union(exhausted)
        eligible = [w for w in cfg["members"] if w not in taken and self.eligible(db, cfg, states, t, w)]
        free = [w for w in eligible if running(db, w) is None and not self.rest_until(db, cfg, w, now)]
        if any("seniority" in cfg["members"][w] for w in free):
            free = [w for w in free if self.member_free(db, cfg, w, t, states, res)]
        if prefer in eligible and running(db, prefer) is None:
            return prefer
        if free:
            return min(free, key=lambda w: (
                rank_order(cfg, t["level"], w),
                t["level"] not in cfg["members"][w].get("takes_first", ()),
                not cfg["members"][w].get("first"),
                w,
            ))
        busy = [w for w in eligible if (mine := running(db, w)) is not None and mine["priority"] > t["priority"]]
        if busy:
            return min(busy, key=lambda w: _busy_score(db, w, now))
        only = set(names(db, t["id"], "only"))
        explicit = [w for w in eligible if running(db, w) is None and self.rest_until(db, cfg, w, now)
                    and (t["member"] == w or {w, cfg["members"][w]["group"]} & only)]
        return min(explicit, default=None)


    def notify(self, db, cfg, states, now, tell, res):
        # Notify reserved busy members (once, at next idle turn end) and warn lead at <= 1 min.
        for tid_s, r in sorted(res.items(), key=lambda kv: int(kv[0])):
            who = r["member"]
            m = cfg["members"][who]
            s = states.get(who)
            mine = running(db, who)
            if not mine or mine["id"] == int(tid_s):
                continue
            stop_key = f"stop {who} {tid_s}"
            asked_stop = loop_notices.was_typed(db, stop_key)
            if s and s["state"] == "idle" and not asked_stop:
                why_no = self.never_type(db, who, s["state"], what=Action.STOP.value)
                if not why_no:
                    if self.external(m) and not self.uses_send(m, Action.STOP.value):
                        tell("NOW", f"not typed {stop_key}", who, mine["id"],
                             f"AEM types only to Claude Code. It should get \"{self.describe_line(Action.STOP.value, who)}\": timed task {tid_s} due at {self.hm(r['not_before'])}")
                    else:
                        tell("ACT", stop_key, who, mine["id"],
                             f"timed task {tid_s} due at {self.hm(r['not_before'])}, bring task {mine['id']} to a safe stop", Action.STOP.value)
            if r["not_before"] - now <= 60 and not r.get("warned_late"):
                state_desc = s["state"] if s else "unknown"
                tell("NOW", f"timed-late {tid_s} {who}", who, int(tid_s),
                     f"timed task {tid_s} due at {self.hm(r['not_before'])}: {called(cfg, who)} is still {state_desc} on task {mine['id']}")
                r["warned_late"] = True
