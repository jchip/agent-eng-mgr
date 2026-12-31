"""Diagnose what work members can take and which decisions would unblock it."""
from collections.abc import Callable
from dataclasses import dataclass
import time

from domain.clock import mins, wait_time
from domain.task import is_dependency_reason
from domain.team import called
from engine.idle_holds import idle_ok_state
from store import loop_activity, loop_tasks
from store.db import get
from store.machines import MachineRepo
from store.queue import running, side_running
from store.state import value
from store.tasks import names as task_names
from views.timed import terminal_text


def busy_with_work(db, who):
    """True when member runs a task, holds a machine on a running task, or has an active aem until wait."""
    if running(db, who) or side_running(db, who):
        return True
    if any(u["member"] == who and not u.get("ended") for u in (value(db, "untils") or {}).values()):
        return True
    return MachineRepo(db).running(who)


def waits_for_task(db, t):
    """True when task t waits on an unfinished dependency or an open look on an --after dependency."""
    looks_at = loop_tasks.looks_at(db, t["id"])
    for n in loop_tasks.needs(db, t["id"]):
        if get(db, n)["state"] != "DONE":
            return True
        if n not in looks_at and loop_tasks.has_open_review(db, n):
            return True
    return False


@dataclass(frozen=True)
class FreeMembers:
    """Work availability, within the integrated assignment policy."""

    team: Callable
    hm: Callable
    pick: Callable
    misfit: Callable
    blocked: Callable
    rest_until: Callable
    external: Callable
    never_type: Callable
    diagnose: Callable
    fits: Callable
    next_line: str
    tell: int
    unblock_soon: int
    only_soon: int

    def coming_free_soon(self, db, cfg, who, now):
        """Reason why a task or look will become free within the unblock horizon."""
        me = cfg["members"][who]
        mine = {who, me["group"]}
        for t in loop_tasks.ready_tasks(db, ordered=True):
            if self.misfit(db, cfg, t, who) is not None:
                continue
            if t["not_before"] and t["not_before"] > now + self.unblock_soon:
                continue
            deps = [get(db, n) for n in loop_tasks.needs(db, t["id"])]
            open_deps = [d for d in deps if d["state"] != "DONE"]
            if open_deps and not all(d["state"] == "RUNNING" and d["due"] and now < d["due"] <= now + self.unblock_soon for d in open_deps):
                continue
            if t["not_before"] and now < t["not_before"] <= now + self.unblock_soon:
                return f"task {t['id']} opens at {self.hm(t['not_before'])}"
            if open_deps:
                first = min(open_deps, key=lambda d: d["due"])
                return f"task {first['id']} due in {mins(first['due'] - now)}"
        for w in loop_tasks.needs_review_soon(db, now, now + self.unblock_soon):
            if w["member"] == who or loop_tasks.worked_on(db, w["id"], who):
                continue
            look_by = task_names(db, w["id"], "look_by")
            if (not look_by or mine & set(look_by)) and ((w["look_level"] or w["level"]) in me["levels"] or who in look_by):
                return f"look on task {w['id']} due in {mins(w['due'] - now)}"
        return None

    def actionable_tasks(self, db, cfg, members, now=None):
        """Open unheld tasks not before their time and not waiting on another task that a member in members could
        start now or after one lead act (--only, level, or answering WAITS).
        Returns [(task, matching_members, why)] ordered by priority, id."""
        if not members:
            return []
        now = time.time() if now is None else now
        out = []
        for t in loop_tasks.pending_work(db, ordered=True):
            if t["hold"]:
                continue
            if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
                continue
            only = task_names(db, t["id"], "only")
            level_only = t["state"] == "READY" and not only and not t["member"]
            fit = [w for w in members if self._fits_after_lead_action(db, cfg, t, w, only, level_only)]
            if not fit:
                continue
            if t["state"] == "WAITS":
                why = f"WAITS: {t['note']}" if t["note"] else "WAITS for answer"
            elif level_only:
                blk = self.blocked(db, cfg, t)
                why = f"level {t['level']}" + (f", {blk}" if blk else "")
            elif only:
                who_s = ", ".join(called(cfg, w) for w in only)
                blk = self.blocked(db, cfg, t)
                why = f"only {who_s}" + (f", {blk}" if blk else "")
            else:
                blk = self.blocked(db, cfg, t)
                why = f"belongs to {called(cfg, t['member'])}" + (f", {blk}" if blk else "")
            out.append((t, fit, why))
        return out

    def _fits_after_lead_action(self, db, cfg, task, who, only, level_only):
        member = cfg["members"][who]
        candidate = dict(task, member=None)
        if level_only:
            if not member["levels"] or task["level"] in member["levels"]:
                return False
            candidate["level"] = member["levels"][0]
        elif task["state"] == "READY":
            if only and {who, member["group"]}.intersection(only):
                return False
            if not only and task["member"] == who:
                return False
        return self.fits(db, cfg, candidate, who, ignore_only=True)

    def member_free_within(self, db, states, who, now, horizon, cfg=None):
        """True when who is free now or its running task is due within horizon seconds."""
        s = states.get(who)
        mine = running(db, who)
        if mine:
            return bool(mine["due"] and now < mine["due"] <= now + horizon)
        if busy_with_work(db, who):
            return False
        until = self.rest_until(db, cfg or self.team(), who, now)
        if until and until > now + horizon:
            return False
        if loop_tasks.member_has_waiting_work(db, who):
            return False
        return s is None or s["state"] in ("idle", "shell")

    def of_idle_ok_tasks(self, db, cfg, states, now):
        """Ride-along lines for free idle-ok members about actionable tasks whose --only members are not free
        and will not get free within ONLY_SOON. Never NOW and never triggers a notice by itself."""
        idle_ok, _ = idle_ok_state(db, cfg, now)
        free_ok = [w for w in idle_ok
                   if w in states and not cfg["members"][w].get("out") and not self.rest_until(db, cfg, w, now)
                   and states[w]["state"] in ("idle", "shell") and not busy_with_work(db, w)]
        if not free_ok:
            return []
        lines = []
        for t, fit, why in self.actionable_tasks(db, cfg, free_ok, now):
            only = task_names(db, t["id"], "only")
            if only:
                only_members = [
                    w for w, m in cfg["members"].items()
                    if not m.get("out") and {w, m["group"]} & set(only)
                    and self.misfit(db, cfg, t, w) is None
                ]
                if any(self.member_free_within(db, states, w, now, self.only_soon) for w in only_members):
                    continue
            elif t["state"] == "READY" and t["member"]:
                if self._owner_free_soon(db, cfg, states, t, now):
                    continue
            elif t["state"] == "READY":
                fits_level = [
                    w for w, m in cfg["members"].items()
                    if not m.get("out") and w not in idle_ok and self.misfit(db, cfg, t, w) is None
                ]
                if any(self.member_free_within(db, states, w, now, self.only_soon) for w in fits_level):
                    continue
            names = ", ".join(called(cfg, w) for w in fit)
            lines.append(f"idle-ok {names} could do task {t['id']} (P{t['priority']}, {t['level']}): {t['title'][:50]} ({why})")
        return lines

    def _owner_free_soon(self, db, cfg, states, task, now):
        who = task["member"]
        return (
            who in cfg["members"] and self.misfit(db, cfg, task, who) is None
            and self.member_free_within(db, states, who, now, self.only_soon)
        )

    def free_members_info(self, db, cfg, states, now):
        """(free members only the lead can help, [(who, reason)] skipped because work comes free soon)."""
        idle_ok, _ = idle_ok_state(db, cfg, now)
        free, skipped = [], []
        for who, s in states.items():
            m = cfg["members"][who]
            if m.get("out") or who in idle_ok or self.rest_until(db, cfg, who, now) or s["state"] not in ("idle", "shell") or busy_with_work(db, who):
                continue
            t, why = self.pick(db, cfg, who)
            allow_shell = s["state"] == "shell" and not self.external(m) and now - s["since"] >= self.tell
            if t and not self.never_type(db, who, s["state"], allow_shell=allow_shell, what=self.next_line):
                continue
            if s["state"] == "shell" and t and not self.external(m) and now - s["since"] < self.tell:
                skipped.append((who, f"task {t['id']} fits after shell wait"))
                continue
            if t:                               # another notice says why it can't be typed
                skipped.append((who, f"task {t['id']} that fits"))
                continue
            soon = self.coming_free_soon(db, cfg, who, now)
            if soon:
                skipped.append((who, soon))
                continue
            waits = loop_tasks.waiting_for_member(db, who)
            if waits:
                if waits["hold"]:
                    continue
                reason = f"waits for task {waits['id']}"
            elif s["state"] == "shell" and not allow_shell:
                reason = "shell"
            elif not why:
                reason = "no READY tasks"
            else:
                reason = self.diagnose(db, cfg, why, who)
            free.append(dict(who=who, idle=now - s["since"], state=s["state"], levels=m["levels"], why=reason,
                             waits=bool(waits)))
        return free, skipped

    def option_fits(self, db, cfg, task, who, *, ignore_only=False):
        """A suggestion must meet the member's level and all non-relaxed task rules."""
        member = cfg["members"].get(who)
        return bool(member and task["level"] in member["levels"]
                    and self.misfit(db, cfg, task, who, ignore_only=ignore_only) is None)

    def no_fit(self, db, cfg, why, who=None):
        """The short reason from the long ones that eng.pick gives, why no READY task fits a member."""
        joined = " ".join(why)
        if "rests until " in joined:
            return next((w.strip().split(": ", 1)[1] for w in why if "rests until " in w), "resting")
        if "left for " in joined:
            return next((w.strip().split(": ", 1)[1] for w in why if "left for " in w), "left for another")
        if "reserved for " in joined:
            return next((w.strip().split(": ", 1)[1] for w in why if "reserved for " in w), "reserved")
        if "needs seniority " in joined:
            return next(w.strip().split(": ", 1)[1] for w in why if "needs seniority " in w)
        level_fallback = None
        for line in why:
            no, _, reason = line.strip().partition(": ")
            owned = reason.startswith("it belongs to ")
            if not owned and reason != "it is for somebody else":
                continue
            t = get(db, int(no))
            mismatch = False
            if who is not None:
                problem = self.misfit(db, cfg, dict(t, member=None), who, ignore_only=True)
                if problem and not problem.startswith("its level is "):
                    continue
                mismatch = bool(problem)
            if owned:
                members = [t["member"]] if self.fits(db, cfg, t, t["member"]) else []
            else:
                only = task_names(db, t["id"], "only")
                if not only:
                    continue
                members = [w for w in cfg["members"] if self.fits(db, cfg, t, w)]
            title = " ".join(terminal_text(t["title"]).split())[:60]
            names = ", ".join(called(cfg, w) for w in members)
            detail = f"--only task {no} ({title}) " + (f"waits for {names}" if names else "has no eligible member")
            if mismatch:
                level_fallback = level_fallback or detail
            else:
                return detail
        if level_fallback:
            return level_fallback
        if "its level is" in joined:
            return "level"
        for line in why:
            reason = line.strip().partition(": ")[2]
            if is_dependency_reason(reason):
                return reason
        return f"{len(why)} READY don't fit"

    def assignable_ready_count(self, db, cfg):
        """Number of unblocked READY tasks that fit at least one active (non-out) member."""
        ready = 0
        for t in loop_tasks.ready_tasks(db):
            if self.blocked(db, cfg, t) is None and any(
                    not m.get("out") and self.misfit(db, cfg, t, w) is None for w, m in cfg["members"].items()):
                ready += 1
        return ready

    def thin_list_info(self, db, cfg, states, now=None):
        """(assignable READY count, free member count) when READY < free, else None."""
        now_ts = time.time() if now is None else now
        idle_ok, _ = idle_ok_state(db, cfg, now_ts)
        free_count = sum(1 for who, s in states.items()
                         if not cfg["members"][who].get("out") and who not in idle_ok
                         and not self.rest_until(db, cfg, who, now_ts)
                         and s["state"] in ("idle", "shell") and not busy_with_work(db, who))
        if not free_count:
            return None
        ready = self.assignable_ready_count(db, cfg)
        return (ready, free_count) if ready < free_count else None

    def free_lacks_decision(self, db, cfg, states, free_cands, now, free_again):
        """Members in free_cands who could work right now and only lack a lead decision (unheld WAITS/RED not just
        alerted, or unblocked P1 task whose eligible members are not free within ONLY_SOON)."""
        if not free_cands:
            return []
        who_list = [f["who"] for f in free_cands]
        found = set()
        # 1. Free member owns (or can take) an unheld WAITS or non-look RED task not already alerted within free_again.
        for t in loop_tasks.open_decisions(db):
            if (t["not_before"] and now < t["not_before"]) or waits_for_task(db, t):
                continue
            last_rep = loop_activity.latest_report(db, t["id"])
            if last_rep and now - last_rep["at"] < free_again:
                if last_rep["state"] == "QUESTION" and not wait_time(last_rep["line"] or ""):
                    continue
                if last_rep["state"] == "RED":
                    continue
            for w in who_list:
                if t["member"] in (None, w) and self.misfit(db, cfg, t, w) is None:
                    found.add(w)
        # 2. Unblocked P1 READY task that a free member could take after one lead decision, when no eligible member is free soon.
        for t, fit, _ in self.actionable_tasks(db, cfg, who_list, now):
            if t["state"] != "READY" or t["priority"] != 1 or self.blocked(db, cfg, t) is not None:
                continue
            only = task_names(db, t["id"], "only")
            if only:
                elig = [w for w, m in cfg["members"].items() if not m.get("out") and {w, m["group"]} & set(only) and self.misfit(db, cfg, t, w) is None]
                if any(self.member_free_within(db, states, w, now, self.only_soon) for w in elig):
                    continue
            elif t["member"]:
                if self._owner_free_soon(db, cfg, states, t, now):
                    continue
            else:
                elig = [w for w, m in cfg["members"].items() if not m.get("out") and self.misfit(db, cfg, t, w) is None]
                if any(self.member_free_within(db, states, w, now, self.only_soon) for w in elig):
                    continue
            found.update(fit)
        return [w for w in who_list if w in found]
