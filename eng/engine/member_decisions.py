"""One member's decisions for a single observation, in delivery order."""
from dataclasses import dataclass
import os
from typing import Callable

from domain.clock import mins
from domain.idle_cache import request_deadline
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import value
from . import idle_rotation, side_wait
from .member_context import cache_left, group_cache_ttl
from .session_activity import fresh


@dataclass(frozen=True)
class Timing:
    remind: int
    tell: int
    stuck: int
    quota: int
    timer_min: int
    worth: int
    cache_ends: int
    idle_clear: int


@dataclass(frozen=True)
class Context:
    can_type: Callable
    idle_limit: Callable
    report: Callable
    problem: Callable
    allowed: Callable
    emit: Callable
    keep: Callable
    idle_ok: Callable
    rotate: Callable


@dataclass(frozen=True)
class Member:
    db: object
    cfg: dict
    who: str
    s: dict
    now: float
    tell: Callable
    timing: Timing
    context: Context
    never_type: Callable
    external: Callable
    uses_send: Callable
    describe_line: Callable
    pending_stop: Callable
    pick: Callable
    continues_work: Callable
    hm: Callable

    @property
    def episode(self):
        return f"{self.who} {int(self.s['since'])} {self.s.get('session', '')}"

    def types(self, what, key, task, text, allow_shell=False):
        who, tell, m = self.who, self.tell, self.cfg["members"][self.who]
        end = request_deadline(self.cfg, who, self.s, what, key)
        if end is not None and self.now >= end:
            # Keep unrelated work behind the required save even when it is too late to request one.
            return what == Action.SAVE
        if not idle_rotation.permits(self.db, self.cfg, who, self.s, self.now, what, key):
            return False
        why_no = self.never_type(self.db, who, self.s["state"], allow_shell=allow_shell, what=what,
                            answer=key.startswith(("answer ", side_wait.PREFIX)),
                            stop_key=key if what == Action.STOP.value else None)
        if not why_no:
            if self.external(m) and not self.uses_send(m, what):
                tell("NOW", f"not typed {key}", who, task,
                     f"AEM types only to Claude Code. It should get \"{self.describe_line(what, who)}\": {text}")
                return False
            tell("ACT", key, who, task, text, what)
            return True
        elif what in (Action.NEXT.value, Action.RENAME.value):
            tell("LATER", f"{key} never", who, task, f"{text}. AEM types nothing: {why_no}")
        else:
            tell("NOW", f"{key} never", who, task, f"{text}. AEM types no {what}: {why_no}")
        return False

    def out(self):
        """A member marked out still gets saved and cleared once unless keeping context."""
        db, cfg, who, s, now, tell = self.db, self.cfg, self.who, self.s, self.now, self.tell
        m = cfg["members"][who]
        out_keep = set(value(db, "out_keep") or [])
        if who in out_keep or m.get("manage_context"):
            return
        out_clear = dict(value(db, "out_clear") or {})
        entry = out_clear.get(who)
        if entry and entry.get("done"):
            return
        state, used = s["state"], s["used"]
        if state not in ("idle", "shell") or not self.context.can_type(m) or fresh(db, who, s):
            return
        episode, types = self.episode, self.types
        saved = (value(db, "saved") or {}).get(who)
        bad_save = self.context.problem(db, who, saved, s, now)
        if bad_save:
            tell("NOW", f"save-bad {who} {int(saved['at'])}", who, None, f"cannot clear: {bad_save}")
            return
        if self.context.allowed(saved, s, now, db, who):
            self.context.emit(db, cfg, who, s, episode, f"after save: handoff saved {saved['file']}", False, tell, types)
            return
        if used < self.context.idle_limit(cfg, who):
            if entry:
                out_clear[who] = {**entry, "done": True}
                value(db, "out_clear", out_clear)
            return
        if state != "idle":
            return
        rep_file = self.context.report(db, who, s, now)
        if rep_file:
            self.context.emit(db, cfg, who, s, episode, f"no save, report is there (out with {used // 1000}k context)", True, tell, types)
        else:
            types(Action.SAVE.value, f"save-out {episode}", None, f"out with {used // 1000}k context (save first)")

    def decide(self):
        db, who, s, now = self.db, self.who, self.s, self.now
        idle, state = now - s["since"], s["state"]
        managed = self.cfg["members"][who].get("manage_context")
        if state in ("idle", "shell", "busy"):
            self.health()
        if managed and self.context.rotate(self):
            return
        if state not in ("idle", "shell", "busy"):
            if idle >= self.timing.remind:
                self.tell("NOW", f"{state} {self.episode}", who, None,
                          f"{state} for {mins(idle)}. " + (f"{s['why']}. AEM types nothing to it" if s.get("why") else
                                                           "Look at its window, a question may be open"))
            return
        if state == "busy":
            return
        never = self.never_type(db, who, state, what=Action.NEXT.value)
        pending, stop_key = self.pending_stop(db, who)
        if pending:
            if state == "idle":
                self.types(Action.STOP.value, stop_key, pending["id"], f"bring held task {pending['id']} to a safe stop")
            return
        untils = value(db, "untils") or {}
        mine, side = running(db, who), side_running(db, who)
        mine_u = untils.get(str(mine["id"])) if mine else None
        waits = loop_tasks.waiting_for_member(db, who)
        ended = [u for u in untils.values() if u["member"] == who and u.get("ended")]
        self.timer(mine)
        clearing = False
        if self.context.can_type(self.cfg["members"][who]):
            clearing = not managed and self.manage_context(mine or side or waits, mine_u, ended)
            self.rename()
        for u in ended:
            self.wait_ended(u)
        if state == "shell":
            self.shell(mine, mine_u)
        elif mine:
            if not mine_u:
                self.remind(mine, clearing, never)
            elif not managed and not clearing and not ended:
                self.waiting_side()
        elif not clearing:
            self.free(side, untils)

    def waiting_side(self):
        m = self.cfg["members"][self.who]
        if (m.get("send") or self.external(m)) and not m.get("answer_send"):
            return
        task, key = side_wait.offer(self.db, self.cfg, self.who, self.s, self.now, self.pick)
        if task and not loop_notices.was_typed(self.db, key) and not side_wait.claimed(self.db, key):
            self.types(Action.NEXT.value, key, task["id"], "waiting for a log, this side task fits")

    def health(self):
        db, who, s, now, tell = self.db, self.who, self.s, self.now, self.tell
        state = s["state"]
        quiet = now - max(s.get("wrote", now), value(db, "awake") or 0)
        if state == "busy" and quiet >= self.timing.stuck:
            tell("NOW", f"stuck {who} {int(s['wrote'])}", who, None, f"busy, but nothing written for {mins(quiet)}")
        if s.get("quota") is not None and s["quota"] < self.timing.quota:
            tell("LATER", f"quota {who} {int(now // 18000)}", who, None, f"{s['quota']:.0f} % of its quota is left")
        if state == "busy":
            for u in (value(db, "untils") or {}).values():
                if u["member"] == who and u.get("ended") == "timeout":
                    tell("NOW", f"until-timeout {who} {u['task']} {u['id']}", who, u["task"],
                         f"wait on {os.path.basename(u['file'])} timed out at {self.hm(u['by'])}")

    def timer(self, mine):
        db, who, s, now = self.db, self.who, self.s, self.now
        timer_end = s.get("timer_end")
        if mine and timer_end and timer_end - now > self.timing.timer_min:
            saved = (value(db, "saved") or {}).get(who)
            if not self.context.allowed(saved, s, now, db, who):
                started = loop_activity.latest_start(db, mine["id"], include_answer=True)
                self.types(Action.LATER_CMD.value, f"ask-later {who} {mine['id']} {int(started)}", mine["id"],
                           f"sleeps on a timer until {self.hm(timer_end)}, use aem later", allow_shell=True)

    def manage_context(self, has_task, mine_u, until_ended):
        db, cfg, who, s, now, tell = self.db, self.cfg, self.who, self.s, self.now, self.tell
        if fresh(db, who, s):
            return False
        state, used, idle, m = s["state"], s["used"], now - s["since"], cfg["members"][who]
        episode, types = self.episode, self.types
        clearing = compacting = False
        limit, grp_limit = m.get("context"), self.context.idle_limit(cfg, who)
        ttl, ends = group_cache_ttl(cfg, who), cache_left(cfg, who, s, now)
        saved = (value(db, "saved") or {}).get(who)
        fitting = None if (has_task or state != "idle") else self.pick(db, cfg, who)[0]
        ready = None if (fitting is None or idle < self.timing.remind or m.get("send")) else fitting
        ckey = f"compact {who} {int(s.get('cache_ends', 0))} {s.get('session', '')}"

        def clear_or_save(reason, force_save=False):
            rep_file = None if force_save else self.context.report(db, who, s, now)
            if rep_file:
                return self.context.emit(db, cfg, who, s, episode, f"no save, report is there ({reason})", True, tell, types)
            return types(Action.SAVE.value, f"save {episode}", None, f"{reason} (save first)")

        bad_save = self.context.problem(db, who, saved, s, now)
        if bad_save:
            tell("NOW", f"save-bad {who} {int(saved['at'])}", who, None, f"cannot clear: {bad_save}")
            clearing = True
        elif self.context.allowed(saved, s, now, db, who):
            clearing = self.context.emit(db, cfg, who, s, episode, f"after save: handoff saved {saved['file']}", False, tell, types)
        elif not m.get("state") and has_task and used >= self.timing.worth and ends is not None and 0 < ends <= self.timing.cache_ends:
            if not m.get("send") and not until_ended and not loop_notices.was_typed(db, ckey):
                compacting = types(Action.COMPACT.value, ckey, has_task["id"], f"its cache ends in {mins(ends)} with {used // 1000}k context")
        elif not m.get("state") and not mine_u and limit and used >= limit and idle >= self.timing.remind:
            clearing = clear_or_save(f"idle with {used // 1000}k context, its limit is {limit // 1000}k", force_save=bool(has_task))
        elif ready and used >= self.timing.worth and not self.continues_work(db, ready, who):
            clearing = clear_or_save(f"idle with {used // 1000}k context, task {ready['id']} is new work")
        elif not has_task and state == "idle" and fitting is None and used >= grp_limit:
            idle_ok, _ = self.context.idle_ok(db, cfg, now)
            clearing = self.idle_context(idle, idle_ok, ttl, ends, clear_or_save)
        elif not m.get("state") and not has_task and state == "shell" and used >= self.timing.worth and ends is not None and 0 < ends <= self.timing.cache_ends:
            clearing = types(Action.SAVE.value, f"save {episode}", None, f"its cache ends in {mins(ends)} with {used // 1000}k context (save first)")
        return clearing or compacting

    def idle_context(self, idle, idle_ok, ttl, ends, clear_or_save):
        db, cfg, who, used = self.db, self.cfg, self.who, self.s["used"]
        hold_why = self.context.keep(db, cfg, who)
        if hold_why:
            if ends is not None and 0 < ends <= self.timing.cache_ends:
                return clear_or_save(f"its cache ends in {mins(ends)} with {used // 1000}k context ({hold_why})", force_save=True)
            return False
        if who in idle_ok:
            why = f"idle-ok, {used // 1000}k context"
        elif ttl is not None and ttl < self.timing.idle_clear:
            why = f"cache {mins(ttl)}, {used // 1000}k context"
        elif ends is not None and 0 < ends <= self.timing.cache_ends:
            why = f"its cache ends in {mins(ends)} with {used // 1000}k context"
        elif idle >= self.timing.idle_clear:
            why = f"idle {mins(idle)} with {used // 1000}k context"
        else:
            return False
        return clear_or_save(why)

    def rename(self):
        db, who, s, m = self.db, self.who, self.s, self.cfg["members"][self.who]
        if not m.get("state"):
            shuffled, name = value(db, "shuffled"), m["name"]
            if shuffled and "session" in s and s.get("name") != name:
                self.types(Action.RENAME.value, f"rename {int(shuffled * 1000)} {who} {s['session']}", None,
                      f"its session is called {s.get('name') or 'nothing'}")

    def wait_ended(self, u):
        who, s, m, tell, types = self.who, self.s, self.cfg["members"][self.who], self.tell, self.types
        state = s["state"]
        ukey = f"{who} {u['task']} {u['id']}"
        base = os.path.basename(u["file"])
        if u["ended"] == "timeout":
            why_ended = f"wait on {base} timed out at {self.hm(u['by'])}"
            tell("NOW", f"until-timeout {ukey}", who, u["task"], why_ended)
        else:
            why_ended = f"wait on {base} matched {u['matched']!r}"
        if m.get("send"):
            if state == "idle":
                if m.get("answer_send"):
                    types(Action.NEXT.value, f"until {ukey}", u["task"], why_ended)
                else:
                    tell("NOW", f"until-no-send {ukey}", who, u["task"],
                         f"{why_ended}. It has no answer_send: tell it yourself")
        elif state in ("idle", "shell"):
            types(Action.NEXT.value, f"until {ukey}", u["task"], why_ended, allow_shell=True)

    def shell(self, mine, mine_u):
        db, cfg, who, now, tell = self.db, self.cfg, self.who, self.now, self.tell
        idle, m, episode, types = now - self.s["since"], cfg["members"][who], self.episode, self.types
        if mine and not mine_u:
            waited = min(idle, now - mine["changed"])
            if mine["minutes"] and waited > mine["minutes"] * 60:
                handed = int(loop_activity.latest_start(db, mine["id"]))
                tell("NOW", f"shell-over {who} {mine['id']} {handed}", who, mine["id"],
                     f"waits for a command for {mins(waited)} (over {mine['minutes']} min) without aem until")
            elif waited >= self.timing.stuck:
                tell("LATER", f"shell {episode} {mine['id']}", who, mine["id"],
                     f"a command of its own runs for {mins(idle)}, and it does nothing else")
        if not mine and idle >= self.timing.tell and not self.external(m):    # a Claude Code member with only a leftover shell counts as free
            t = self.pick(db, cfg, who)[0]
            if t:
                types(Action.NEXT.value, f"next {episode} {t['id']}", t["id"],
                      f"no task for {mins(idle)}, a command of its own runs, this task fits", allow_shell=True)

    def remind(self, mine, clearing, never):
        db, who, now, tell = self.db, self.who, self.now, self.tell
        m, episode, types = self.cfg["members"][who], self.episode, self.types
        idle = min(now - self.s["since"], now - mine["changed"])         # it may have got the task just now
        handed = int(loop_activity.latest_start(db, mine["id"]))
        answer = loop_activity.answer_for(db, mine["id"], who)
        idle_ok, _ = self.context.idle_ok(db, self.cfg, now)
        due = idle >= self.timing.remind and not loop_tasks.has_open_question(db, who) and not clearing
        sent = loop_notices.typed_at(db, answer["key"]) if answer else None
        settled = answer and (sent or (m.get("send") and answer["state"] == "ANSWER"))
        if answer and not answer["read"]:
            if m.get("send") and not m.get("answer_send"):
                tell("NOW", f"answered {who} {mine['id']} {answer['id']}", who, mine["id"],
                     "its answer came and it is idle. It has no answer_send: tell it yourself")
            elif not sent and (m.get("send") or due or (answer["state"] == "ANSWER_KEEP" and not clearing)):
                types(Action.NEXT.value, answer["key"], mine["id"], "its answer came and it is idle")
            elif (due and sent and not (never or m.get("send")) and answer["state"] == "ANSWER"
                  and now - sent >= self.timing.remind and not loop_notices.exists(db, f"not typed {answer['key']}")):
                if (end := request_deadline(self.cfg, who, self.s, Action.NEXT, "remind ")) is None or now < end:
                    types(Action.NEXT.value, answer["key"], mine["id"], "its answer came and it is idle")
        elif due and who not in idle_ok and not settled and (not m.get("send") or m.get("answer_send")):
            types(Action.NEXT.value, f"remind {episode} {mine['id']} {handed}", mine["id"], f"idle for {mins(idle)} with a task")
        if idle >= self.timing.tell and who not in idle_ok and not never:
            tell("NOW", f"idle {episode} {mine['id']} {handed}", who, mine["id"],
                 f"idle for {mins(idle)} with a task, and no report")

    def free(self, side_mine, untils):
        db, cfg, who, now = self.db, self.cfg, self.who, self.now
        idle, m, episode, types = now - self.s["since"], cfg["members"][who], self.episode, self.types
        res_due = any(r.get("member") == who and (r.get("not_before") or 0) <= now
                      for r in (value(db, "reservations") or {}).values())
        if idle >= self.timing.remind or res_due:
            t, _ = self.pick(db, cfg, who)
            if t:
                types(Action.NEXT.value, f"next {episode} {t['id']}", t["id"], f"idle for {mins(idle)}, this task fits")
            elif side_mine and idle >= self.timing.remind and loop_activity.has_clear_message(db, who):
                side_u = untils.get(str(side_mine["id"]))
                if not (side_u and not side_u.get("ended")):
                    handed = int(loop_activity.latest_start(db, side_mine["id"]))
                    open_question = loop_tasks.has_open_question(db, who)
                    can_remind = not m.get("send") or bool(m.get("answer_send"))
                    if can_remind and not open_question:
                        types(Action.NEXT.value, f"remind {episode} {side_mine['id']} {handed}", side_mine["id"],
                              f"idle for {mins(idle)} with a task")
