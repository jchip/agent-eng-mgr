"""Shared delivery history, clear eligibility and the commit before Enter."""
from dataclasses import dataclass
import re
import time
from typing import Callable

from domain.values import ActionKind as Action
from store import loop_activity, loop_notices
from store.queue import running
from store.reports import message
from store.state import value
from . import idle_rotation


def previous(db, n, *clears, failed_handout=False):
    who, what = n["member"], n["types"]
    cleared = loop_notices.latest_typed(db, who, *clears)
    answered = loop_activity.latest_answer(db, n["task"]) if n["task"] else 0
    returned = loop_activity.latest_return(db, n["task"]) if n["task"] else 0
    u = (value(db, "untils") or {}).get(str(n["task"])) if n["task"] else None
    until_at = u["ended_at"] if (n["key"].startswith("until ") and u and u.get("ended_at")) else 0
    after = max(cleared, answered, returned, until_at)
    cutoff = reopen_boundary(db, n)
    if failed_handout:
        return loop_notices.failed_handout(db, who, n["task"], after, cutoff)
    return loop_notices.last_task_delivery(db, who, what, n["task"], after,
                                            skip_next=n["key"].startswith("remind "), after_notice=cutoff)


def reopen_boundary(db, n):
    return loop_activity.reopened_after(db, n["task"]) if n["types"] == Action.NEXT and n["task"] else 0


def update_handout_key(db, n):
    if n["key"].startswith(("next ", "side ")) and (cutoff := reopen_boundary(db, n)):
        n["key"] += f" reopened {cutoff}"


@dataclass(frozen=True)
class Clear:
    progressed: Callable
    direct_report: Callable
    allowed: Callable
    record: Callable
    defer: Callable
    timer_min: int

    def source(self, db, who, state, now, direct):
        if direct:
            path = self.direct_report(db, who, state, now)
            return ("report", path) if path else None
        saved = (value(db, "saved") or {}).get(who)
        if self.allowed(saved, state, now, db, who):
            return "handoff", saved["file"]

    def timer(self, state, now):
        end = state.get("timer_end")
        return end if end and end - now > self.timer_min else None

    def finish(self, db, n, team, info, timer, *, rotation_at=None):
        who = n["member"]
        saved = dict(value(db, "saved") or {})
        entry = saved.get(who)
        if rotation_at is None or (entry and entry["at"] <= rotation_at):
            saved.pop(who, None)
            value(db, "saved", saved)
        out_clear = dict(value(db, "out_clear") or {})
        if who in out_clear or team()["members"].get(who, {}).get("out"):
            out_clear[who] = {**(out_clear.get(who) or {}), "done": True}
            value(db, "out_clear", out_clear)
        kind, path = info or (None, None)
        if rotation_at is not None:
            entry = None
        deferred = entry and entry.get("deferred_task")
        if timer and entry and not deferred:
            mine = running(db, who)
            if mine:
                self.defer(db, who, mine["id"], timer, entry["file"], n["typed"])
                deferred = True
        if deferred:
            message(db, who, "Your context was cleared.")
        elif kind == "report" and path:
            message(db, who, f"Your context was cleared. Your last report: {path}")
        elif entry or path:
            message(db, who, f"Your context was cleared. Read your handoff first: {(entry or {}).get('file') or path}")


@dataclass(frozen=True)
class Delivery:
    clear: Clear
    team: Callable
    folder: Callable
    program: str
    hm: Callable
    line: Callable
    describe: Callable
    never_type: Callable
    clear_idle_ok: Callable
    log: Callable
    line_of: Callable
    tell: int
    timed_wake: str
    pick: Callable
    rotation_settle: int

    def safe_path(self):
        return re.fullmatch(r"[\w./-]+", self.folder() + self.program)

    def rotation_source(self, db, who, s, now):
        return idle_rotation.source(db, who, s, now, self.clear.allowed, self.rotation_settle)

    def record(self, db, n, info, timer):
        n["typed"] = time.time()
        loop_notices.mark_typed(db, n["id"], n["typed"])
        if n["types"] == Action.CLEAR:
            self.clear.record(db, n)
        if n["types"] in (Action.CLEAR, Action.RESTART):
            self.clear.finish(db, n, self.team, info, timer)
        if n["types"] == Action.NEXT and n["key"].startswith("next "):
            self.clear_idle_ok(db, n["member"])
        loop_notices.commit_delivery(db)

    def log_delivery(self, n):
        self.log(n["typed"], self.line_of(n))
