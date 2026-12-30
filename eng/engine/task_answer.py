"""Lead replies and transfers of waiting tasks."""
from collections.abc import Callable
from dataclasses import dataclass

from domain.errors import No
from domain.team import called, lead_only
from store import assignment, reports
from store.db import get, note, put
from store.queue import running, side_running
from store.state import value
from .lease_admin import free_hint
from .member_choice import answered_own_task
from .task_blocking import held
from .work_reports import RED_KEEP_LABEL, store


def pending_red_keep(db, t, latest=None):
    if t["state"] != "RUNNING" or t["hold"] or not t["member"]:
        return False
    latest = latest or reports.latest(db, t["id"])
    if not latest or latest["state"] != "RED_KEEP" or latest["member"] != t["member"]:
        return False
    # Log order distinguishes a restart even when its timestamp equals the report's.
    return reports.since_start(db, t["id"], f"{RED_KEEP_LABEL}: {latest['line']}")


@dataclass(frozen=True)
class AnswerRouting:
    misfit: Callable
    blocked: Callable
    member_free: Callable
    not_for: Callable
    observed_busy: Callable

    def target(self, db, cfg, t, to):
        members = cfg["members"]
        target = to if to in members else next((i for i, m in members.items() if m["name"] == to), None)
        if target is None:
            raise No(f"unknown member for --to: {to}")
        if why := self.misfit(db, cfg, dict(t, member=None), target):
            raise No(f"task {t['id']} cannot go to {called(cfg, target)}: {why}")
        return target

    def check(self, db, cfg, t):
        target = t["member"]
        why = self.blocked(db, cfg, t)
        if not why and not self.member_free(db, cfg, target, t, None, value(db, "reservations") or {}):
            why = "the member is not free for this task"
        if why:
            raise No(f"task {t['id']} cannot go to {called(cfg, target)}: {why}")

    def defer(self, db, cfg, t, who):
        no, target = t["id"], t["member"]
        if why := self.not_for(db, cfg, t, target):
            if machines := held(db, no):
                raise No(f"{why}. To free its machines: {free_hint(who, machines)}")
            put(db, no, member=None)
            return f"stored. Task {no} is READY for another member: {why}"
        busy = side_running if t["side"] else running
        if (cfg["members"][target].get("out") or busy(db, target) or self.blocked(db, cfg, t)
                or self.observed_busy(db, target)):
            assignment.mark_return(db, no, target)
            return f"stored. Task {no} comes first at {called(cfg, target)}'s next: aem next"


@dataclass(frozen=True)
class TaskAnswers:
    team: Callable
    data: Callable
    checked: Callable
    routing: AnswerRouting
    start: Callable

    def answer(self, who, no, text, file="", *, to=None):
        """Resume with the current member or hand the task directly to the named member."""
        lead_only(self.team(), who, "answer")
        text, file = self.checked(text, file)
        with self.data() as db:
            cfg = self.team()
            lead_only(cfg, who, "answer")
            t = get(db, no)
            old = t["member"]
            if to is None and pending_red_keep(db, t):
                rid = store(db, no, "ANSWER_KEEP", who, text, file)
                reply = f"Lead's answer to task {no}: {text}" + (f" ({file})" if file else "")
                reports.message(db, old, reply)
                reports.expect_reading(db, t, old, rid)
                return f"stored. Task {no} keeps running with {called(cfg, old)}"
            queued = to is not None and t["state"] == "READY" and answered_own_task(db, t, old)
            if (t["state"] not in ("WAITS", "RED") and not queued) or t["hold"] or not old:
                raise No(f"nobody waits for an answer to task {no}: it is {t['state']}")
            target = old if to is None else self.routing.target(db, cfg, t, to)
            rid = store(db, no, "ANSWER", who, text, file)
            put(db, no, state="READY", note="", member=target)
            ready = get(db, no)
            if to is not None:
                self.routing.check(db, cfg, ready)
                if target != old:
                    reports.message(db, old, f"STOPPED: task {no} was handed to {called(cfg, target)}. Don't go on with it")
                    note(db, who, no, f"handed over from {called(cfg, old)} to {called(cfg, target)}")
            elif result := self.routing.defer(db, cfg, ready, who):
                return result
            self.start(db, cfg, ready, target)
            note(db, target, no, "answer started")
            reports.expect_reading(db, ready, target, rid)
            verb = "runs again" if target == old else "runs"
            return f"stored. Task {no} {verb} with {called(cfg, target)}"
