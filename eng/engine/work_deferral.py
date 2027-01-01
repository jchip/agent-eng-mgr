"""Member handoffs and log waits."""
from collections.abc import Callable
from dataclasses import dataclass
import os
import time

from domain.errors import No
from domain.team import called
from domain.values import PLAIN
from store.db import get, note, put
from store.machines import MachineRepo
from store.queue import running, side_running
from store.state import value
from . import log_wait, wait_preference
from .logs import log_info


def drop_until(db, no):
    untils = dict(value(db, "untils") or {})
    if untils.pop(str(no), None) is not None:
        value(db, "untils", untils)


@dataclass(frozen=True)
class WorkDeferral:
    """Defer work, acknowledge stops and record log waits."""

    team: Callable
    data: Callable
    clock: Callable
    hm: Callable
    command: Callable
    checked: Callable
    drop_until: Callable
    pending_stop: Callable
    stop_instructions: Callable
    max_age: Callable
    minutes: Callable
    session_of: Callable
    log_anchor: Callable

    def later(self, who, no=None, when=None, file=""):
        """Save a handoff for a deferred task or acknowledge a lead's hold."""
        cfg = self.team()
        if who not in cfg["members"]:
            raise No(f"{who} is not a member in team.json")
        if no is None:
            with self.data() as db:
                mine = running(db, who)
            if not mine:
                return "You have no running task to defer."
            return (
                f"Don't sleep on a long timer for task {mine['id']}.\n"
                f"Save your state to a file and run:\n"
                f"  {self.command('later', who)} {mine['id']} HH:MM --file <state file>\n"
                "Then cancel any running timer and end your turn. AEM keeps the clock, clears your context, and gives the task back at HH:MM."
            )
        if not when:
            raise No("aem later TASK HH:MM|now --file STATE needs a time (HH:MM or now)")
        if not file:
            raise No("aem later needs --file STATE")
        _, file = self.checked("-", file)
        now = time.time()
        if now - os.path.getmtime(file) > self.max_age():
            raise No(f"this file is older than {self.minutes(self.max_age())}. Write down where you are now")
        not_before = None if when.lower() == "now" else self.clock(when)
        cur = self.session_of(cfg, who)
        entry = dict(at=now, file=file, deferred_task=no, **({"session": cur["session"]} if cur.get("session") else {}))
        with self.data() as db:
            stopping = self._save_deferred(db, cfg, who, no, not_before, entry)
        if stopping:
            return f"Task {no} stays on hold. State saved ({file}). End your turn now."
        if not_before:
            return f"deferred task {no} until {self.hm(not_before)}. State saved ({file}). End your turn now; your context will be cleared"
        return f"returned task {no} to READY. State saved ({file}). End your turn now; your context will be cleared"

    def _save_deferred(self, db, cfg, who, no, not_before, entry):
        file = entry["file"]
        t = get(db, no)
        pending, _ = self.pending_stop(db, who)
        stopping = pending is not None and pending["id"] == no and not_before is None
        if not stopping and (t["state"] != "RUNNING" or t["member"] != who):
            raise No(f"task {no} does not run with {called(cfg, who)}")
        self.drop_until(db, no)
        MachineRepo(db).release(no)
        deferred = dict(value(db, "deferred") or {})
        deferred[str(no)] = {"file": file, "prefer": who, "at": entry["at"]}
        value(db, "deferred", deferred)
        if not stopping or not (running(db, who) or side_running(db, who)):
            value(db, "saved", {**(value(db, "saved") or {}), who: entry})
        if stopping:
            put(db, no, member=None)
            note(db, who, no, f"stopped safely: {file}")
        else:
            put(db, no, state="READY", member=None, due=None, not_before=not_before)
            when_label = self.hm(not_before) if not_before else "now"
            note(db, who, no, f"later until {when_label}: {file}")
        return stopping

    def stop_msg(self, who):
        """A lead's hold takes precedence over a timed reservation."""
        cfg = self.team()
        if who not in cfg["members"]:
            raise No(f"{who} is not a member in team.json")
        with self.data() as db:
            pending, _ = self.pending_stop(db, who)
            if pending:
                return self.stop_instructions(pending, who)
            reservations = value(db, "reservations") or {}
            res = next(((int(tid), r) for tid, r in reservations.items() if r.get("member") == who), None)
            mine = running(db, who)
        if not res:
            return "No timed task is reserved for you right now."
        tid, r = res
        due_hm = self.hm(r.get("not_before")) or "soon"
        if mine:
            return (
                f"A timed task ({tid}) is due at {due_hm}. Bring task {mine['id']} to a safe stop, "
                f"save your state with:\n  {self.command('later', who)} {mine['id']} now --file <state file>\n"
                "or report if you are done."
            )
        return f"A timed task ({tid}) is due at {due_hm}. Stay ready for it."

    def end_wait_msg(self, who):
        """Fixed instructions printed when an external member still has a timer or background command before /clear."""
        cfg = self.team()
        if who not in cfg["members"]:
            raise No(f"{who} is not a member in team.json")
        return (
            "Your context needs to be cleared, but a timer or background command is still running. "
            "Cancel any timer and wait for or stop your background command, then end your turn."
        )

    def until(self, who, no, file, matches, by, no_compact=False, *, fail_marker=None, stall_after=None):
        """Records a local log wait for a running task. The loop watches only new bytes at the end."""
        cfg = self.team()
        if who not in cfg["members"]:
            raise No(f"{who} is not a member in team.json")
        if not file or not file.strip():
            raise No("--file must not be empty")
        if not matches or any(not m for m in matches):
            raise No("--match must not be empty")
        if fail_marker is not None and not PLAIN.fullmatch(fail_marker):
            raise No("--fail-marker expects a plain tag of at most 40 characters")
        if stall_after is not None and not 1 <= stall_after < 1440:
            raise No("--stall-after expects 1 to 1439 minutes")
        path = os.path.abspath(os.path.expanduser(file))
        end = self.clock(by)
        found = self.log_anchor(path)
        pos, anchor = found if found else (0, None)
        info = log_info(path)
        with self.data() as db:
            t = get(db, no)
            if t["member"] != who or t["state"] != "RUNNING":
                raise No(f"task {no} does not run with you")
            now = time.time()
            untils = dict(value(db, "untils") or {})
            old = untils.get(str(no), {}).get("id", 0)
            # Milliseconds, but never an ID again: what was kept for one wait must not reach the next.
            wait_id = value(db, "until_last_id", max(int(now * 1000), old + 1, (value(db, "until_last_id") or 0) + 1))
            wait = dict(id=wait_id, task=no, member=who, file=path, matches=list(matches),
                        by=end, pos=pos, anchor=anchor, at=now, ended=None, ended_at=None, matched=None, line=None,
                        fail_marker=fail_marker, stall_after=stall_after, log_info=info)
            untils[str(no)] = wait
            value(db, "untils", untils)
            note(db, who, no, f"waits for {path} until {self.hm(end)}")
            choice = "\n" + wait_preference.record(db, who, no, until=untils[str(no)]["id"]) if no_compact else ""
        return f"watching {path} until {self.hm(end)}. {log_wait.diagnostics(wait)}{choice}"
