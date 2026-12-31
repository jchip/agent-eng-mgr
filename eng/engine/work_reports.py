"""Member reports and task state transitions."""

from domain.assistants import member as assistant
from collections.abc import Callable
from dataclasses import dataclass
import os
import time

from domain.errors import No
from domain.task import Report, Task, report_text
from domain.team import called
from engine.work_handoff import stopped
from store import assignment, chains, reports, tasks as task_store
from store.db import get, insert, note, put
from store.loop_activity import record_reopen
from store.machines import MachineRepo
from store.queue import running
from store.state import value
from . import idle_rotation, review, review_chain, wait_preference
from .session_activity import fresh

RED_KEEP_LABEL = "RED (going on)"


def report_file(file):
    if file and not (os.path.isfile(file) and os.path.getsize(file)):
        raise No(f"the file is missing or empty: {file}")
    return os.path.abspath(file) if file else ""


def store(db, no, state, who, line, file):
    rid = reports.add(db, time.time(), no, state, who, line, file)
    label = {"RED_KEEP": RED_KEEP_LABEL, "ANSWER_KEEP": "ANSWER (going on)"}.get(state, state)
    note(db, who, no, f"{label}: {line}")
    return rid


def still(cfg, who): return who if who in cfg["members"] else None


def rotation_hold(db, cfg, who):
    if cfg["members"].get(who, {}).get("manage_context"):
        state = (value(db, "states") or {}).get(who, {})
        if idle_rotation.pause_for_checkpoint(db, cfg, who, state, time.time()):
            return "Context rotation must finish before AEM offers more work"


@dataclass(frozen=True)
class WorkReports:
    """Apply a member report and offer follow-on work."""

    team: Callable
    data: Callable
    clock: Callable
    hm: Callable
    held: Callable
    record_rest: Callable
    pick: Callable
    continues_work: Callable
    never_type: Callable
    worth: Callable
    file_path: Callable
    store_report: Callable
    drop_until: Callable
    settle_report: Callable
    context_limit: Callable
    give: Callable
    messages: Callable

    def checked(self, line, file):
        """The line and the file of a report or an answer."""
        return report_text(line), self.file_path(file)

    def report(self, who, no, state, line, file="", keep=False, escalate=False, no_compact=False):
        submitted = Report.submitted(state, line, file, keep, escalate, no_compact)
        line, file = submitted.line, self.file_path(file)
        with self.data() as db:
            cfg = self.team()
            t = get(db, no)
            task = Task.from_record(t, bool(task_store.linked(db, no, "look_at")))
            if t["state"] == "RED" and chains.reviewing(db, no):
                raise No("the review already returned a verdict. Wait for the next round")
            outcome = task.report(submitted, who, called(cfg, task.member))
            rotation = rotation_hold(db, cfg, who) if outcome.offer_next else None
            wait_hm, stored_state = outcome.wait, outcome.stored
            rid = self.store_report(db, no, stored_state, who, line, file)
            if escalate:
                esc = sorted(set(value(db, "escalated_reports") or []) | {rid})
                value(db, "escalated_reports", esc)
            out = [f"stored: task {no} {'RED (going on)' if keep else stored_state}"]
            more = outcome.offer_next and who in cfg["members"]
            if not task.state.is_open():                 # an addition, or the same report again
                out[0] += f". It stays {t['state']}"
            elif t["hold"]:                             # only the lead ends a stop
                if state != "GREEN":
                    put(db, no, note=line)
                out += [] if more else [stopped(t)]
            elif keep:
                put(db, no, note=line)
                machines = self.held(db, no)
                have = f" with {', '.join(machines)}" if machines else ""
                out.append(f"Task {no} keeps running{have} until you report again or run aem free")
            elif wait_hm:
                at = self.clock(wait_hm)
                self.drop_until(db, no)
                put(db, no, state="READY", not_before=at, due=None, note=line)
                record_reopen(db, who, no)
                if file:
                    deferred = dict(value(db, "deferred") or {})
                    deferred[str(no)] = {"file": file, "prefer": who, "at": time.time()}
                    value(db, "deferred", deferred)
                note(db, "eng", no, f"not before {self.hm(at)} (from WAIT)")
                out.append(f"Task {no} is READY, not before {self.hm(at)}")
                out += [f"{m} stays yours. When nothing of yours runs there: aem free {m}" for m in self.held(db, no)]
            elif outcome.target is not None:
                out += self.settle_report(db, cfg, t, state, line, file, outcome.target.value)
            review_chain.delivery(db, task, rid, stored_state, outcome.target is not None)
            if no_compact:
                out.append(wait_preference.record(db, who, no, report=rid))
            big = more and (rotation or self.context_limit(db, cfg, who))
            out += [self.give(db, cfg, who)] if more and not big else self.messages(db, who)
            out += [big] if big else []
        return "\n".join(out)

    def over_limit(self, db, cfg, who):
        """A line when this member's context must be cleared before the next task. Else None.
        A member that waits for an answer is never cleared, so it goes on at once."""
        m = cfg["members"][who]
        if pause := rotation_hold(db, cfg, who):
            return pause
        state = (value(db, "states") or {}).get(who, {})
        if assistant(m).external:
            return None
        limit = m.get("context")
        used = state.get("used", 0)
        if fresh(db, who, state) or self.never_type(db, who, "idle"):
            return None
        over_limit = limit and used >= limit
        if not m.get("state") and not m.get("send") and (over_limit or used >= self.worth()) and not running(db, who):
            t, _ = self.pick(db, cfg, who)
            if not t or self.continues_work(db, t, who):
                return None
            if not over_limit:
                return f"Your context is {used // 1000}k and task {t['id']} is new work. AEM clears it first, then aem next gives the next task"
        if over_limit:
            return f"Your context is {used // 1000}k, over its limit of {limit // 1000}k. AEM clears it first, then aem next gives the next task"
        return None

    def settle(self, db, cfg, t, state, line, file, new):
        """What DONE, GO, RED, NOGO and QUESTION change. Lines for the member."""
        no, out = t["id"], []
        self.drop_until(db, no)
        put(db, no, state=new, note=line, due=None)
        if state in ("DONE", "GO", "RED", "NOGO") and not t["side"] and t["member"]:
            self.record_rest(db, t["member"])
        if new in ("NOGO", "DONE"):
            MachineRepo(db).release(no)
            for key in ("deferred", "reservations", "task_quiet"):
                d = dict(value(db, key) or {})
                if d.pop(str(no), None) is not None:
                    value(db, key, d)
            if new == "NOGO":
                return ["NO GO recorded. The lead can close the review or link a repair task."]
            out += review.completed(db, no)
            looks = task_store.retained_looks(db, no)
            for look in looks:
                review_chain.prepare(db, t, look["id"], line, file)
                if look["state"] in ("RED", "DONE"):    # it judged an older state of the work
                    again = still(cfg, look["member"])
                    put(db, look["id"], state="READY", member=again, note=f"task {no} is done again: {line} ({file})")
                    assignment.mark_return(db, look["id"], again)
                    note(db, "eng", look["id"], f"back to {called(cfg, again) or 'anybody'}: task {no} is done again")
                    out.append(f"Task {look['id']}, the second look, goes to {called(cfg, again) or 'anybody'} again")
            if t["needs_look"] and not looks:
                new = insert(db, title=f"Second look at task {no}: {t['title']}", kind="look", priority=t["priority"],
                             level=t["look_level"] or t["level"], job=file)
                task_store.link_look(db, new, no)
                review_chain.prepare(db, t, new, line, file)
                note(db, "eng", new, f"made: task {no} needs a look")
                out.append(f"Task {new} is the second look, somebody else does it")
        elif state in ("RED", "NOGO") and chains.reviewing(db, no):
            MachineRepo(db).release(no)
        else:
            out += [f"{m} stays yours. When nothing of yours runs there: aem free {m}" for m in self.held(db, no)]
        if state in ("RED", "NOGO"):
            if decision := review_chain.rejected(db, no, line, file):
                return [decision]
            label = "NO GO" if state == "NOGO" else "RED"
            for n in task_store.linked(db, no, "look_at"):
                work = get(db, n)
                if work["state"] == "DONE":
                    back = still(cfg, work["member"])
                    put(db, n, state="READY", member=back, note=f"look {no} is {label}: {line} ({file})")
                    assignment.mark_return(db, n, back)
                    note(db, "eng", n, f"back to {called(cfg, back) or 'anybody'}: look {no} is {label}")
                    out.append(f"Task {n} goes back to {called(cfg, back) or 'anybody'}")
        return out
