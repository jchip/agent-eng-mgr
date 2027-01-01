"""Describe idle allowances, task delays and member status."""
from collections.abc import Callable
from dataclasses import dataclass
import os
import time

from domain.pane_wait import unsent
from domain.team import called
from engine.free_members import waits_for_task
from engine.idle_holds import idle_ok_state
from store import loop_activity, loop_tasks
from store.db import get
from store.queue import running, side_running
from store.state import value
from . import log_wait, side_wait, task_activity


def deferred_tasks_summary(db, now):
    """Short summary like '27 on hold, 3 later' for open tasks on hold, before not_before, or waiting on another task."""
    on_hold = later = 0
    for t in loop_tasks.pending_work(db):
        if t["hold"]:
            on_hold += 1
        elif (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
            later += 1
    parts = []
    if on_hold:
        parts.append(f"{on_hold} on hold")
    if later:
        parts.append(f"{later} later")
    return ", ".join(parts)


def unblock_hint(db, cfg, free_list):
    """What single lead action would unblock most work, or None."""
    rows = loop_tasks.dependent_counts(db)
    for r in rows:
        t = get(db, r["after"])
        if t["state"] in ("WAITS", "RED"):                  # only a task that waits for the lead: a running one can't be sped up
            return f"unblock task {t['id']} ({r['c']} wait)"
    if free_list:
        levels = cfg["levels"]
        low = min((lvl for f in free_list for lvl in f["levels"]), key=lambda x: levels.index(x))
        return f"add a task of level {low}"
    return None


@dataclass(frozen=True)
class IdleStatus:
    """Describe the current member state with its effective timestamp."""

    hm: Callable
    pick: Callable
    rest_until: Callable
    no_fit: Callable
    remind: int

    def away_line(self, cfg, idle_ok):
        """One summary line listing members marked idle-ok (since, until, why) and members that are out, or None."""
        parts = [f"{called(cfg, w)} idle-ok since {self.hm(v['since'])} until {self.hm(v['until'])} ({v['why']})"
                 for w, v in sorted(idle_ok.items()) if w in cfg["members"]]
        parts += [f"{called(cfg, w)} out ({m['out']})"
                  for w, m in cfg["members"].items() if m.get("out")]
        return ("idle-ok/out: " + "; ".join(parts)) if parts else None

    def member_status(self, db, cfg, who, s, now=None):
        """A member's status in plain words and the timestamp to display beside it."""
        m = cfg["members"][who]
        if m.get("out"):
            return f"out: {m['out']}", None
        mine = running(db, who) or side_running(db, who)
        if mine and mine["id"] in (warnings := task_activity.warnings(db)):
            other = side_running(db, who)
            if not other or other["id"] in warnings:
                return f"nobody is working on task {mine['id']}", None
            mine = other
        task = f" on task {mine['id']}" if mine else ""
        state = s["state"] if s else None
        at = s.get("since") if s else None
        since = self.hm(at) or "?"
        if state == "busy":
            return "works" + task, at
        if state == "waiting":
            text = unsent(s)
            return f"waits with {text}, since {since}" if text else f"waits for an open dialog, since {since}", at
        if state not in (None, "idle", "shell"):
            return f"waits, its window shows {state}, since {since}", at
        asks = loop_tasks.member_question(db, who)
        if asks and not (mine and mine["state"] == "RUNNING"):
            return f"waits for the lead's answer on task {asks['id']}, since {self.hm(asks['changed'])}", at
        stopped = loop_tasks.member_stopped(db, who)
        if stopped:
            return f"waits, task {stopped['id']} is stopped: {stopped['hold']}, since {self.hm(stopped['changed'])}", at
        now_ts = time.time() if now is None else now
        if mine and state in ("idle", "shell"):
            u = (value(db, "untils") or {}).get(str(mine["id"]))
            if u and not u.get("ended"):
                return self._log_wait(db, cfg, who, s, now_ts, mine, u, at)
        if mine and state == "shell":
            return f"waits for a command of its own, task {mine['id']}, since {since}", at
        if mine and state == "idle":
            starts = loop_activity.member_start(db, mine["id"], who)
            start = starts[0] if starts else mine["changed"]
            at = max(at, start) if at is not None else start
            if now_ts - at < self.remind:
                return f"works{task}, since {self.hm(at)}", at
            return f"waits, idle with task {mine['id']}, since {self.hm(at)}", at
        if mine:
            return "works" + task, at
        return self._free_status(db, cfg, who, now_ts, at, since)

    def _log_wait(self, db, cfg, who, state, now, mine, wait, at):
        task, _ = side_wait.offer(db, cfg, who, state, now, self.pick)
        log = f"{os.path.basename(wait['file'])} until {self.hm(wait['by'])}"
        if task:
            text = f"waits, could take side task {task['id']} while task {mine['id']} waits for {log}"
        else:
            text = f"waits for {log}, task {mine['id']}"
        return f"{text}. {log_wait.diagnostics(wait)}", max(at, wait["at"]) if at is not None else wait["at"]

    def _free_status(self, db, cfg, who, now_ts, at, since):
        t, why = self.pick(db, cfg, who)
        until = self.rest_until(db, cfg, who, now_ts)
        if until:
            if t:
                return f"rests until {self.hm(until)}, task {t['id']} fits and is not handed out yet", at
            return f"rests until {self.hm(until)}", at
        head = f"free since {since}, "
        active, _ = idle_ok_state(db, cfg, now_ts)
        q = active.get(who)
        q_note = f" (idle-ok since {self.hm(q['since'])} until {self.hm(q['until'])}: {q['why']})" if q else ""
        if t:
            return head + f"task {t['id']} fits and is not handed out yet" + q_note, at
        return head + (f"no task fits: {self.no_fit(db, cfg, why, who)}" if why else "no task is READY") + q_note, at
