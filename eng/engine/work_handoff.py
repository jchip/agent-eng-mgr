"""Member work selection and display."""
from collections.abc import Callable
from dataclasses import dataclass
import os
import shlex
import time

from domain.errors import No
from domain.task import Task
from domain.team import called
from store import assignment, queue, reports, tasks as task_store
from store.db import get, note, put
from store.queue import running, side_running
from store.state import value
from store.tasks import LINKS, names
from . import ready_assignment, session_activity

NAMES = ("only", "never", "look_by")


def stopped(t): return f"STOPPED: task {t['id']}: {t['hold']}. Don't go on with it"


def is_look(db, t):
    return t["kind"] == "look" or bool(task_store.linked(db, t["id"], "look_at"))


@dataclass(frozen=True)
class WorkHandoff:
    """Select, start and display a member's work."""

    program: str
    team: Callable
    data: Callable
    folder: Callable
    hm: Callable
    hold: Callable
    blocked: Callable
    misfit: Callable
    rest_reason: Callable
    preferred_free: Callable
    pick: Callable
    rest_until: Callable
    dead: Callable
    news: Callable
    clear_idle_ok: Callable
    start_task: Callable
    give_task: Callable
    find_stop: Callable
    stop_text: Callable
    read_messages: Callable
    mark_read: Callable
    task_details: Callable
    format_command: Callable
    present_task: Callable
    ask_task: Callable
    ended_waits: Callable

    def start(self, db, cfg, t, who):
        change = Task.from_record(t).start(who, time.time(), t["minutes"])
        if t["member"]:
            assignment.mark_return(db, t["id"], None)
            if t["member"] != who:
                note(db, "eng", t["id"], f"busy member {t['member']}, returned work goes to {who}")
        put(db, t["id"], **change)
        due = change["due"]
        queue.record_work(db, t["id"], who)
        self.hold(db, cfg, t["id"], task_store.linked(db, t["id"], "machines"), due)
        ready_assignment.release(db, t["id"])
        self.clear_idle_ok(db, who)
        res = dict(value(db, "reservations") or {})
        if res.pop(str(t["id"]), None) is not None:
            value(db, "reservations", res)
        deferred = dict(value(db, "deferred") or {})
        if str(t["id"]) in deferred and deferred[str(t["id"])].get("prefer"):
            deferred[str(t["id"])] = {**deferred[str(t["id"])], "prefer": None}
            value(db, "deferred", deferred)
        note(db, who, t["id"], "started")

    def messages(self, db, who):
        """What this member has to hear, once."""
        new = reports.messages(db, who)
        self.mark_read(db, who)
        return self.news(db, who) + new

    def clear_messages(self, db, who):
        reports.clear_messages(db, who)
        wakes = value(db, "timed_wakes") or {}
        if who in wakes:
            del wakes[who]
            value(db, "timed_wakes", wakes)

    def pending_stop(self, db, who):
        """The first unacknowledged hold of work this member was running."""
        stops = value(db, "hold_stops") or {}
        for no, request in stops.items():
            if request["member"] == who:
                t = get(db, int(no))
                if t["state"] == "WAITS" and t["hold"] and t["member"] == who:
                    return t, request["key"]
        return None, None

    def stop_instructions(self, t, who):
        return (f"{stopped(t)}. Once safely stopped and no longer using its machines, save your state and confirm with:\n"
                f"  {self.format_command('later', who)} {t['id']} now --file <state file>")

    def present(self, db, who, t, head, out):
        """Adds the lines that tell a member its task."""
        session_activity.worked(db, who)
        look = is_look(db, t)
        word = "GO|NOGO" if look else "DONE"
        rep = f"{self.format_command('report', who)} {t['id']} {word} \"<one line>\" --file <report file>"
        if t["job"]:
            out.insert(0, f"Read {t['job']} and report with: {rep}")
        out.extend([head, self.task_details(db, get(db, t["id"])), f"Report: {rep}", "Start now, don't ask first."])
        state_file = ((value(db, "deferred") or {}).get(str(t["id"])) or {}).get("file")
        if state_file:
            label = "Continue from state file:" if os.path.isfile(state_file) else "Missing state file at"
            out.append(f"{label} {state_file}")
        quiet = (value(db, "task_quiet") or {}).get(str(t["id"]))
        if quiet:
            end_hm = quiet.split("-", 1)[1]
            out.append(
                f"Quiet time {quiet}: don't run builds or tests then. "
                f"To wait until after it, save your state and run: {self.format_command('later', who)} {t['id']} {end_hm} --file <state file>"
            )
        if look:
            out.append(f"Needs the lead at once on NOGO? Add --escalate")
        else:
            out.append(f"RED and going on? {self.format_command('report', who)} {t['id']} RED \"<one line>\" --file <report file> --keep (keeps task and machines)")
        if t["kind"] in ("run", "steps"):
            out.append(f"Waiting for a log? {self.format_command('until', who)} {t['id']} --file <log> --match <text> --by HH:MM")

    def ask(self, db, cfg, who, no, mine):
        """Why this member may not have exactly this task now, or None."""
        t = get(db, no)
        if t["state"] != "READY":
            return f"it is {t['state']}" + (f" ({called(cfg, t['member'])})" if t["member"] else "")
        reason = self.blocked(db, cfg, t) or self.misfit(db, cfg, t, who) or self.rest_reason(db, cfg, t, who)
        if reason:
            return reason
        if not t["side"] and mine:
            return f"task {mine['id']} runs with you. Report it first"
        if t["side"] and side_running(db, who):
            return "one side task at a time"
        return self.preferred_free(db, cfg, t, value(db, "states"), value(db, "reservations") or {},
                                   who, rank_only=True)

    def consume_untils(self, db, who, shown_ids):
        """Lines for ended waits on this member's tasks, removing them so each is printed once."""
        untils = dict(value(db, "untils") or {})
        lines, changed = [], False
        for key in list(untils):
            u = untils[key]
            if u["member"] != who or not u.get("ended"):
                continue
            no = u["task"]
            if shown_ids is not None and no not in shown_ids:
                continue
            if u["ended"] == "matched":
                lines.append(f"WAIT ENDED: task {no} matched {u['matched']!r} in {u['file']}")
                lines.append(f"Line: {u['line']}")
            else:
                lines.append(f"WAIT ENDED: task {no} timed out at {self.hm(u['by'])} ({u['file']})")
            untils.pop(key)
            changed = True
        if changed:
            value(db, "untils", untils)
        return lines

    def give(self, db, cfg, who, only=None):
        """The task this member has, or the best one that fits, which starts. The answer to print.
        With only: exactly this task, or an error that says why not."""
        out = self.dead(db) + self.read_messages(db, who)
        pending, _ = self.find_stop(db, who)
        if pending:
            return "\n".join(out + [self.stop_text(pending, who)])
        out += [stopped(t) for t in queue.held_tasks(db, who)]
        out += [f"waiting for the lead's answer on task {n}" for n in queue.waiting(db, who)]
        out += [f"Side task {t['id']} runs with you too: {t['title']}. All of it: aem show {t['id']}" for t in
                queue.side_tasks(db, who)]
        t, side = running(db, who), None
        if only is not None:
            return self._give_requested(db, cfg, who, only, t, out)
        if t:                                               # a side task may start beside it
            side = self.pick(db, cfg, who, side_only=True)[0]
        else:
            t, why = self.pick(db, cfg, who)
            if not t:
                out += self.ended_waits(db, who, None)
                side_run = side_running(db, who)
                if side_run:
                    self.present_task(db, who, side_run, "YOUR TASK", out)
                    return "\n".join(out + (["NO OTHER TASK FITS"] + why if why else []))
                until = self.rest_until(db, cfg, who)
                empty = [f"  rests until {self.hm(until)}"] if until else ["  no task is READY"]
                return "\n".join(out + ["NO TASK FITS"] + (why or empty))
            self.start_task(db, cfg, t, who)

        out += self.ended_waits(db, who, None)
        self.present_task(db, who, t, "YOUR TASK", out)
        if side:
            self.start_task(db, cfg, side, who)
            self.present_task(db, who, side, "ALSO YOURS, A SIDE TASK", out)
        return "\n".join(out)

    def _give_requested(self, db, cfg, who, only, main, out):
        want = get(db, only)
        if want["state"] == "RUNNING" and want["member"] == who:
            out += self.ended_waits(db, who, {only})
            self.present_task(db, who, want, "ALSO YOURS, A SIDE TASK" if want["side"] else "YOUR TASK", out)
            return "\n".join(out)
        why = self.ask_task(db, cfg, who, only, main)
        if why:
            raise No(f"task {only} is not for you now: {why}")
        self.start_task(db, cfg, want, who)
        self.present_task(db, who, want, "ALSO YOURS, A SIDE TASK" if want["side"] and main else "YOUR TASK", out)
        return "\n".join(out)

    def command(self, name, who):
        """A command that works in any folder and window."""
        return f"python3 {shlex.quote(os.path.abspath(self.program))} {name} --dir {shlex.quote(self.folder())} --from {who}"

    def describe(self, db, t):
        no = t["id"]
        linked = {k: ", ".join(map(str, task_store.linked(db, no, k))) for k in LINKS}
        cfg = self.team()
        who = {k: ", ".join(called(cfg, w) for w in names(db, no, k)) for k in NAMES}
        quiet = (value(db, "task_quiet") or {}).get(str(no))
        state_file = ((value(db, "deferred") or {}).get(str(no)) or {}).get("file")
        escalate = no in set(value(db, "escalate_tasks") or [])
        rows = [("Job", t["job"]), ("Done when", t["done_when"]), ("Seniority", assignment.minimum(db, no)),
                ("Machines", linked["machines"]),
                ("Before", ", ".join(map(str, sorted(assignment.later(db, no))))),
                ("After", linked["after"]), ("Looks at", linked["look_at"]), ("Continues", t["continues"]),
                ("Only", who["only"]), ("Never", who["never"]),
                ("Needs a look", t["needs_look"] and (f"by {who['look_by']}" if who["look_by"] else "yes")),
                ("Look level", t["look_level"]),
                ("Side task", t["side"] and "it leaves its member free for others"),
                ("Escalate", escalate and "yes"),
                ("Minutes", t["minutes"]),
                ("Not before", self.hm(t["not_before"])), ("Quiet", quiet), ("State file", state_file),
                ("Until", self.hm(t["due"])), ("On hold", t["hold"]), ("Note", t["note"])]
        for r in reports.questions_and_answers(db, no):
            rows.append((r["state"].capitalize(), r["line"] + (f" ({r['file']})" if r["file"] else "")))
        head = f"Task {no} (priority {t['priority']}, {t['kind']}, {t['level']}): {t['title']}"
        return "\n".join([head] + [f"{k}: {v}" for k, v in rows if v])

    def next_task(self, who, task=None):
        with self.data() as db:
            cfg = self.team()
            if who not in cfg["members"]:
                raise No(f"{who} is not a member in team.json" + (". The lead uses add, edit, answer, status and show"
                                                                 if who in cfg["meta"]["lead"] else ""))
            return self.give_task(db, cfg, who, task)
