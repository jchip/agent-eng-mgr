"""One member's decisions for a single observation, in delivery order."""
from dataclasses import dataclass
import os
from typing import Callable

from domain.clock import mins
from domain.idle_cache import request_deadline
from domain.pane_wait import unsent
from domain.values import ActionKind as Action
from store import loop_activity, loop_notices, loop_tasks
from store.queue import running, side_running
from store.state import value
from . import eligibility, idle_rotation, ready_assignment, side_wait, wait_compact
from .member_context import manage_context, wait_holds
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
    assignments: dict = None

    @property
    def episode(self):
        return f"{self.who} {int(self.s['since'])} {self.s.get('session', '')}"

    def ready_due(self):
        if self.s.get("since") is None:
            return False
        if self.s["state"] == "shell":
            return (self.now - self.s["since"] >= self.timing.tell
                    and not self.external(self.cfg["members"][self.who]))
        return self.s["state"] == "idle"

    def wakeable(self):
        db, cfg, who, s, now = self.db, self.cfg, self.who, self.s, self.now
        m = cfg["members"][who]
        resume = idle_rotation.entry(db, who) if m.get("manage_context") else {}
        resume_key = idle_rotation.resume_prefix(resume) if idle_rotation.resume_pending(db, who, resume) else None
        return (not m.get("out") and ready_assignment.available(s) and (resume_key or self.ready_due()) and not running(db, who)
                and not (self.external(m) and not self.uses_send(m, Action.NEXT))
                and not self.never_type(db, who, s["state"], allow_shell=True, what=Action.NEXT)
                and not (value(db, "timed_wakes") or {}).get(who)
                and idle_rotation.permits(db, cfg, who, s, now, Action.NEXT, resume_key or "next "))

    def side_wait(self):
        m = self.cfg["members"][self.who]
        if m.get("manage_context") or not ready_assignment.available(self.s):
            return None
        if (m.get("send") or self.external(m)) and not m.get("answer_send"):
            return None
        if self.never_type(self.db, self.who, self.s["state"], what=Action.NEXT, answer=True):
            return None
        return side_wait.eligible_wait(self.db, self.cfg, self.who, self.s, self.now)[1]

    def ready_task(self, side_only=False):
        if self.assignments is None:
            return self.pick(self.db, self.cfg, self.who, side_only=side_only)[0]
        return self.assignments.get(self.who)

    def next_key(self, task):
        base = f"next {self.who} {task}"
        key = ready_assignment.key(self.db, self.who, task, base)
        return f"next {self.episode} {task}" if key == base else key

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
                            stop_key=key if what == Action.STOP.value else None, target=eligibility.wake_target(key, task))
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
        if s.get("presence") in ("offline", "lost"):
            return self.away()
        managed = self.cfg["members"][who].get("manage_context")
        if state in ("idle", "shell", "busy"):
            self.health()
        # A held task's stop goes first, whatever the wait needs.
        if wait_compact.review(self) and not self.pending_stop(db, who)[0]:
            return
        if managed and self.context.rotate(self):
            return
        if state not in ("idle", "shell", "busy"):
            if idle >= self.timing.remind:
                why = s.get("why") or ((text := unsent(s)) and f"It has {text}")
                self.tell("NOW", f"{state} {self.episode}", who, None,
                          f"{state} for {mins(idle)}. " + (f"{why}. AEM types nothing to it" if why else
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
            clearing = (not managed and not wait_holds(db, self.cfg, who, self.s, now)
                        and manage_context(self, mine or side or waits, mine_u, ended))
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

    def away(self):
        s, who = self.s, self.who
        if s["presence"] == "lost":
            self.tell("NOW", f"remote lost {self.episode}", who, None,
                      f"lost on {s['host']}. Check connector {s['connector']} and its session. Running work stays assigned.")

    def waiting_side(self):
        m = self.cfg["members"][self.who]
        if (m.get("send") or self.external(m)) and not m.get("answer_send"):
            return
        task, key = side_wait.offer(self.db, self.cfg, self.who, self.s, self.now,
                                    lambda *a, **kw: (self.ready_task(side_only=True), []))
        if task:
            key = ready_assignment.key(self.db, self.who, task["id"], key)
            if not loop_notices.was_typed(self.db, key) and not side_wait.claimed(self.db, key):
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

    def rename(self):
        db, who, s, m = self.db, self.who, self.s, self.cfg["members"][self.who]
        if not self.external(m):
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
        if not mine and self.ready_due():    # a Claude Code member with only a leftover shell counts as free
            t = self.ready_task()
            if t:
                types(Action.NEXT.value, self.next_key(t["id"]), t["id"],
                      f"no task for {mins(idle)}, a command of its own runs, this task fits", allow_shell=True)

    def remind(self, mine, clearing, never):
        db, who, now, tell = self.db, self.who, self.now, self.tell
        m, episode, types = self.cfg["members"][who], self.episode, self.types
        idle = min(now - self.s["since"], now - mine["changed"])         # it may have got the task just now
        handed = int(loop_activity.latest_start(db, mine["id"]))
        answer = loop_activity.answer_for(db, mine["id"], who)
        idle_ok, _ = self.context.idle_ok(db, self.cfg, now)
        due = idle >= self.timing.remind and not clearing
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
        elif (due and who not in idle_ok and not settled and not loop_tasks.has_open_question(db, who)
              and (not m.get("send") or m.get("answer_send"))):
            types(Action.NEXT.value, f"remind {episode} {mine['id']} {handed}", mine["id"], f"idle for {mins(idle)} with a task")
        if idle >= self.timing.tell and who not in idle_ok and not never:
            tell("NOW", f"idle {episode} {mine['id']} {handed}", who, mine["id"],
                 f"idle for {mins(idle)} with a task, and no report")

    def free(self, side_mine, untils):
        db, cfg, who, now = self.db, self.cfg, self.who, self.now
        idle, m, episode, types = now - self.s["since"], cfg["members"][who], self.episode, self.types
        if self.ready_due():
            t = self.ready_task()
            if not t and ((self.external(m) and not self.uses_send(m, Action.NEXT))
                          or self.never_type(db, who, self.s["state"], what=Action.NEXT)):
                t = self.pick(db, cfg, who)[0]  # keep the existing lead notice for undeliverable work
            if t:
                types(Action.NEXT.value, self.next_key(t["id"]), t["id"], f"idle for {mins(idle)}, this task fits")
            elif side_mine and idle >= self.timing.remind and loop_activity.has_clear_message(db, who):
                side_u = untils.get(str(side_mine["id"]))
                if not (side_u and not side_u.get("ended")):
                    handed = int(loop_activity.latest_start(db, side_mine["id"]))
                    open_question = loop_tasks.has_open_question(db, who)
                    can_remind = not m.get("send") or bool(m.get("answer_send"))
                    if can_remind and not open_question:
                        types(Action.NEXT.value, f"remind {episode} {side_mine['id']} {handed}", side_mine["id"],
                              f"idle for {mins(idle)} with a task")
