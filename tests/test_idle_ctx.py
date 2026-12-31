"""1000: clear an idle member's context while cached, direct clear vs save-first, follow-up holds,
group limits/caches, post-clear free handling, safety guards, and 2-min remind with start-now text."""
import glob, json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_ctx import FakeLive
from test_window import Windows
import test_send
import loop, window

TYPE = os.path.join(ROOT, "eng", "type_line.py")
MIN = 60


class IdleCtxBase(FakeLive):
    def fresh_report(self, name="rep.md", body="task report\n", mtime=None):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        at = self.now if mtime is None else mtime
        os.utime(p, (at, at))
        return p

    def finish_fresh(self, who, task_id, state="DONE", name=None):
        self.now += 5
        rep = self.fresh_report(name or f"rep-{task_id}.md")
        eng.report(who, task_id, state, f"finished {task_id}", rep)
        return rep

    def rounds_log(self):
        p = os.path.join(self.team, "rounds.log")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().splitlines()

    def set_limits(self, **kw):
        cfg = eng.team()
        cfg.setdefault("limits", {}).update(kw)
        eng.config("lead", json.dumps(cfg))

    def hhmm_at(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(self.now + offset_sec))


class Req1WhenToClear(IdleCtxBase):
    def test_1_idle_ok_keeps_warm_context(self):
        a = self.add("work", only=["ada"])
        self.gets("ada", a)
        rep = self.finish_fresh("ada", a)
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "waiting on build")
        self.set("ada", "idle", 10, used=80_000, cache_ends=self.now + 55 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        self.round(41 * MIN)
        self.assertEqual(self.typed_to("ada"), [])
        self.round(5 * MIN)
        self.assertEqual(self.typed_to("ada"), ["/clear"])
        self.assertIn(rep, eng.next_task("ada"))

    def test_1_without_idle_ok_waits_for_cache_window(self):
        a = self.add("work", only=["ada"])
        self.gets("ada", a)
        self.finish_fresh("ada", a)
        self.set("ada", "idle", 5 * MIN, used=80_000, cache_ends=self.now + 50 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        self.round(4 * MIN)
        self.assertEqual(self.typed_to("ada"), [])
        self.round(1 * MIN)
        self.assertEqual(self.typed_to("ada"), [])
        self.round(35 * MIN)
        self.assertEqual(self.typed_to("ada"), ["/clear"])

    def test_1_short_cache_group_clears_in_first_free_round(self):
        self.set_limits(cache_minutes={"red": 60, "blue": 5})
        a = self.add("work", only=["dora"])
        self.gets("dora", a)
        self.finish_fresh("dora", a)
        self.set("dora", "idle", 0, used=80_000)
        self.round()
        self.assertEqual(self.typed_to("dora"), ["/clear"])

    def test_1_always_clears_before_cache_ends(self):
        self.set_limits(cache_minutes={"red": 15})
        a = self.add("work", only=["ada"])
        self.gets("ada", a)
        self.finish_fresh("ada", a)
        # 4 min idle -> 11 min of cache left -> wait
        self.set("ada", "idle", 4 * MIN, used=80_000)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        # 6 min idle -> 9 min of cache left (<= 10 min) -> clears before cache ends
        self.round(2 * MIN)
        self.assertEqual(self.typed_to("ada"), ["/clear"])

    def test_1_not_when_running_question_shell_or_fitting_ready(self):
        # Running task
        a = self.add("running", only=["ada"])
        self.gets("ada", a)
        self.set("ada", "idle", 12 * MIN, used=80_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertNotIn("/clear", self.typed_to("ada"))
        self.assertNotIn(loop.line("save", "ada"), self.typed_to("ada"))

        # Open QUESTION
        b = self.add("question", only=["ben"])
        self.gets("ben", b)
        eng.report("ben", b, "QUESTION", "which option?")
        eng.idle_ok("lead", "ben", self.hhmm_at(30 * MIN), "waiting")
        self.set("ben", "idle", 12 * MIN, used=80_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [])

        # Background command running (shell)
        c = self.add("shell", only=["cleo"])
        self.gets("cleo", c)
        self.finish_fresh("cleo", c)
        eng.idle_ok("lead", "cleo", self.hhmm_at(30 * MIN), "waiting")
        self.set("cleo", "shell", 12 * MIN, used=80_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [])

        # Fitting READY task exists (at 80k < WORTH 100k -> hands out next, does NOT idle-clear)
        d = self.add("done work", only=["dora"])
        self.gets("dora", d)
        self.finish_fresh("dora", d)
        self.add("fits dora", only=["dora"])
        eng.idle_ok("lead", "dora", self.hhmm_at(30 * MIN), "waiting")
        self.set("dora", "idle", 30, used=80_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("dora"), [loop.line("next", "dora")])


class Req2DirectClearVsSave(IdleCtxBase):
    def test_2_direct_clear_after_done_go_and_green_and_rounds_log(self):
        # DONE with fresh report -> direct /clear, no save, rounds.log notes it, next names report
        a = self.add("work a", only=["ada"])
        self.gets("ada", a)
        rep_a = self.finish_fresh("ada", a, "DONE")
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "idle")
        self.set("ada", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/clear"])
        self.assertIn("ada:clear(no save, report is there", self.rounds_log()[-1])
        b = self.add("next work", only=["ada"])
        out = eng.next_task("ada")
        self.assertIn(f"Your last report: {rep_a}", out)
        self.assertIn(f"Task {b} ", out)

        # GO on a look task -> direct /clear, next names report
        w = self.add("for look", only=["cleo"], needs_look=True, look_by=["ben"])
        self.gets("cleo", w)
        self.finish_fresh("cleo", w, "DONE")
        look_id = w + 1
        self.gets("ben", look_id)
        rep_go = self.finish_fresh("ben", look_id, "GO")
        eng.idle_ok("lead", "ben", self.hhmm_at(30 * MIN), "idle")
        self.set("ben", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), ["/clear"])
        self.assertIn("ben:clear(no save, report is there", self.rounds_log()[-1])
        self.add("after look", only=["ben"])
        self.assertIn(f"Your last report: {rep_go}", eng.next_task("ben"))

        # GREEN with fresh report (task later dropped so member is free) -> direct /clear
        g = self.add("green task", only=["dora"])
        self.gets("dora", g)
        rep_g = self.finish_fresh("dora", g, "GREEN")
        self.edit(g, hold="pause")
        self.edit(g, state="DROPPED")
        eng.idle_ok("lead", "dora", self.hhmm_at(30 * MIN), "idle")
        self.set("dora", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("dora"), ["/clear"])
        self.add("after green", only=["dora"])
        self.assertIn(f"Your last report: {rep_g}", eng.next_task("dora"))

    def test_2_save_first_for_no_report_red_handed_back_stale_or_untasked_work(self):
        # 1) No task / no report -> save first
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "idle")
        self.set("ada", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])
        self.assertIn("ada:save(", self.rounds_log()[-1])
        self.assertIn("save first", self.rounds_log()[-1])

        # 2) Last task handed back (even after an earlier GREEN) -> save first
        t_back = self.add("give back", only=["ben"])
        self.gets("ben", t_back)
        self.finish_fresh("ben", t_back, "GREEN")
        self.now += 5
        eng.free_task("ben", t_back, "need other box")
        eng.idle_ok("lead", "ben", self.hhmm_at(30 * MIN), "idle")
        self.set("ben", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [loop.line("save", "ben")])

        # 3) Report file written BEFORE task started (stale mtime) -> save first
        stale = self.fresh_report("stale.md", mtime=self.now - 300)
        t_stale = self.add("stale rep", only=["cleo"])
        self.gets("cleo", t_stale)
        eng.report("cleo", t_stale, "DONE", "done", stale)
        eng.idle_ok("lead", "cleo", self.hhmm_at(30 * MIN), "idle")
        self.set("cleo", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [loop.line("save", "cleo")])

        # 4) Untasked work since the report (asked > rep_at) -> save first
        t_extra = self.add("done then extra", only=["dora"])
        self.gets("dora", t_extra)
        self.finish_fresh("dora", t_extra, "DONE")
        rep_at = self.now
        eng.idle_ok("lead", "dora", self.hhmm_at(30 * MIN), "idle")
        self.set("dora", "idle", 10, used=80_000, asked=rep_at + 10, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("dora"), [loop.line("save", "dora")])

        # 5) Last task RED look -> reviewer is free, must save first
        self.new_team("redcase")
        with eng.data() as db:
            loop.value(db, "tmux", self.fake_server)
            loop.value(db, "mode", "live")
        self.typed.clear()
        w = self.add("work", only=["ada"], needs_look=True, look_by=["ben"])
        self.gets("ada", w)
        self.finish_fresh("ada", w, "DONE")
        lk = w + 1
        self.gets("ben", lk)
        self.finish_fresh("ben", lk, "NOGO")
        eng.idle_ok("lead", "ben", self.hhmm_at(30 * MIN), "idle")
        self.set("ben", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [loop.line("save", "ben")])

    def test_2_missing_empty_or_stale_save_blocks_clear_and_tells_lead_once(self):
        # Missing handoff file
        gone = os.path.join(self.dir, "gone.md")
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(at=self.now, file=gone, session="sess-ada")})
        self.set("ada", "idle", 10, used=80_000, asked=self.now - 10, cache_ends=self.now + 50 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        bad = [n for n in self.lead_notices() if "cannot clear" in n["text"]]
        self.assertEqual(len(bad), 1, self.lead_notices())
        # Not repeated on later rounds
        self.round(60)
        self.round(60)
        self.assertEqual(self.typed_to("ada"), [])
        self.assertEqual(len([n for n in self.lead_notices() if "cannot clear" in n["text"]]), 1)

        # Empty handoff file
        empty = os.path.join(self.dir, "empty.md")
        open(empty, "w").close()
        with eng.data() as db:
            loop.value(db, "saved", {"ben": dict(at=self.now, file=empty, session="sess-ben")})
        self.set("ben", "idle", 10, used=80_000, asked=self.now - 10, cache_ends=self.now + 50 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [])
        self.assertTrue(any("empty" in n["text"] for n in self.lead_notices()))

        # Stale handoff file (> 30 min older than saved['at'])
        old = self.fresh_report("old-save.md", mtime=self.now - loop.LATER - 60)
        with eng.data() as db:
            loop.value(db, "saved", {"cleo": dict(at=self.now, file=old, session="sess-cleo")})
        self.set("cleo", "idle", 10, used=80_000, asked=self.now - 10, cache_ends=self.now + 50 * MIN)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [])
        self.assertTrue(any("stale" in n["text"] for n in self.lead_notices()))

    def test_2_ignored_save_tells_lead_once_and_never_clears(self):
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "idle")
        self.set("ada", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])

        # Member goes busy and returns idle WITHOUT calling eng save -> NO clear, lead told ONCE across episodes
        self.now += 60
        self.set("ada", "idle", 5, used=82_000, cache_ends=self.now + 8 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])
        alerts1 = [n for n in self.lead_notices() if "not typed again" in n["text"]]
        self.assertEqual(len(alerts1), 1, self.lead_notices())

        # A third idle episode does NOT repeat the lead notice or clear
        self.now += 60
        self.set("ada", "idle", 5, used=82_000, cache_ends=self.now + 7 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])
        alerts2 = [n for n in self.lead_notices() if "not typed again" in n["text"]]
        self.assertEqual(len(alerts2), 1, self.lead_notices())

    def test_2_same_rule_applies_before_unrelated_task(self):
        cfg = eng.team()
        cfg["members"]["ada"]["context"] = 300_000
        eng.config("lead", json.dumps(cfg))
        a = self.add("first", only=["ada"])
        b = self.add("unrelated", only=["ada"])
        self.gets("ada", a)
        with eng.data() as db:
            loop.value(db, "states", {"ada": dict(state="busy", since=self.now, used=150_000)})
        rep_a = self.finish_fresh("ada", a, "DONE")
        self.assertEqual(self.task(b)["state"], "READY")

        # Fresh DONE report -> direct /clear (NO save) before unrelated task b
        self.set("ada", "idle", 130, used=150_000, cache_ends=self.now + 40 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/clear"])
        self.assertIn("ada:clear(no save, report is there", self.rounds_log()[-1])

        # New session after /clear -> next names last report and gives task b
        self.now += 150
        self.set("ada", "idle", 130, used=0, session="sess-ada-2")
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/clear", loop.line("next", "ada")])
        out = eng.next_task("ada")
        self.assertIn(f"Your last report: {rep_a}", out)
        self.assertIn(f"Task {b} ", out)


class Req3FollowUpAndLookHolds(IdleCtxBase):
    def test_3_continues_ready_or_waits_keeps_context_until_10_min_before_cache_end(self):
        dep = self.add("other dep", only=["ben"])
        a = self.add("part 1", only=["ada"])
        self.gets("ada", a)
        self.finish_fresh("ada", a, "DONE")
        self.add("part 2", only=["ada"], continues=a, after=[dep])  # READY, blocked on dep
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "waiting on dep")

        # 20 min idle, 30 min cache left -> keeps context (nothing typed!)
        self.set("ada", "idle", 20 * MIN, used=80_000, cache_ends=self.now + 30 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])

        # Within 10 min of cache end -> ALWAYS save first (even with fresh DONE report!)
        self.round(21 * MIN)
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])
        self.assertIn("continues task", self.rounds_log()[-1])

        # Also when --continues task is held (WAITS)
        c = self.add("part 1b", only=["cleo"])
        self.gets("cleo", c)
        self.finish_fresh("cleo", c, "DONE")
        self.add("part 2b", only=["cleo"], continues=c, hold="waiting lead")
        eng.idle_ok("lead", "cleo", self.hhmm_at(30 * MIN), "waiting")
        self.set("cleo", "idle", 20 * MIN, used=80_000, cache_ends=self.now + 30 * MIN)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [])
        self.round(21 * MIN)
        self.assertEqual(self.typed_to("cleo"), [loop.line("save", "cleo")])

    def test_3_last_task_waits_for_look_keeps_context_then_always_saves(self):
        a = self.add("needs look", only=["ada"], needs_look=True, look_by=["ben"])
        self.gets("ada", a)
        self.finish_fresh("ada", a, "DONE")
        look_id = a + 1
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "waiting on look")

        # Look is READY -> keeps context while cache has > 10 min left
        self.set("ada", "idle", 15 * MIN, used=80_000, cache_ends=self.now + 30 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])

        # Look is RUNNING -> still keeps context
        self.gets("ben", look_id)
        self.round(5 * MIN)
        self.assertEqual(self.typed_to("ada"), [])

        # Within 10 min of cache end -> ALWAYS save first, NEVER direct /clear
        self.round(16 * MIN)
        self.assertEqual(self.typed_to("ada"), [loop.line("save", "ada")])
        self.assertIn("waits for look", self.rounds_log()[-1])

        # Once look reports GO -> no longer held; another builder clears directly
        c = self.add("needs look 2", only=["dora"], needs_look=True, look_by=["cleo"])
        self.gets("dora", c)
        self.finish_fresh("dora", c, "DONE")
        lk2 = c + 1
        self.gets("cleo", lk2)
        self.finish_fresh("cleo", lk2, "GO")
        eng.idle_ok("lead", "dora", self.hhmm_at(30 * MIN), "idle")
        self.set("dora", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("dora"), ["/clear"])


class Req4GroupLimitsConfig(IdleCtxBase):
    def test_4_default_50k_and_per_group_limit_and_validation(self):
        # Default 50k (no limits.idle_context in config)
        a = self.add("work", only=["ada"])
        self.gets("ada", a)
        self.finish_fresh("ada", a, "DONE")
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "idle")
        self.set("ada", "idle", 10, used=49_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])
        self.set("ada", "idle", 10, used=50_000, cache_ends=self.now + 9 * MIN)
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/clear"])

        # Per-group override in config: red=80k, blue=20k
        self.set_limits(idle_context={"red": 80_000, "blue": 20_000}, cache_minutes={"red": 60, "blue": 5})
        b = self.add("red work", only=["ben"])
        self.gets("ben", b)
        self.finish_fresh("ben", b, "DONE")
        eng.idle_ok("lead", "ben", self.hhmm_at(30 * MIN), "idle")
        self.set("ben", "idle", 10, used=70_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertEqual(self.typed_to("ben"), [])
        self.set("ben", "idle", 10, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round(60)
        self.assertEqual(self.typed_to("ben"), ["/clear"])

        d = self.add("blue work", only=["dora"])
        self.gets("dora", d)
        self.finish_fresh("dora", d, "DONE")
        self.set("dora", "idle", 0, used=20_000)
        self.round()
        self.assertEqual(self.typed_to("dora"), ["/clear"])

        # Validation rejects 0, negative, non-int, bool
        for field in ("cache_minutes", "idle_context"):
            for bad in (0, -1, "50", True):
                cfg = eng.team()
                cfg["limits"][field] = {"red": bad}
                self.no(f"limits.{field}.red", eng.config, "lead", json.dumps(cfg))


class Req5AfterClearFree(IdleCtxBase):
    def test_5_after_clear_stays_free_no_next_and_not_told_as_new_free_member(self):
        self.add("high only", level="high", only=["ada"])
        self.now += loop.LEAD_QUIET + 10
        # cleo (low) has no fitting task, free 30 min -> told once in summary
        self.set("cleo", "idle", loop.LATER, used=80_000, cache_ends=self.now + 9 * MIN)
        self.round()
        free_notices = [n for n in self.lead_notices() if "cleo" in n["text"] and "free" in n["text"]]
        self.assertEqual(len(free_notices), 1, self.lead_notices())
        self.assertEqual(self.typed_to("cleo"), [loop.line("save", "cleo")])
        self.assertIn("cleo:save(", self.rounds_log()[-1])

        # cleo is briefly busy running eng save -> free_told must NOT be dropped!
        self.now += 30
        self.set("cleo", "busy", 0, used=82_000, wrote=self.now)
        self.round()
        hfile = self.fresh_report("cleo-handoff.md")
        with eng.data() as db:
            loop.value(db, "saved", {"cleo": dict(at=self.now + 5, file=hfile, session="sess-cleo")})
        self.now += 30
        self.set("cleo", "idle", 5, used=82_000, asked=self.now - 28, cache_ends=self.now + 44 * MIN)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [loop.line("save", "cleo"), "/clear"])
        self.assertIn("cleo:clear(after save:", self.rounds_log()[-1])

        # After /clear: new session, 0k context, stays free, NO next typed, NOT told as new free member!
        self.now += 60
        self.set("cleo", "idle", 0, used=0, session="sess-cleo-2")
        self.round()
        self.assertEqual(eng.status()["states"]["cleo"]["used"], 0)
        self.round(5 * MIN)
        self.assertEqual(self.typed_to("cleo"), [loop.line("save", "cleo"), "/clear"])
        self.assertEqual(len([n for n in self.lead_notices() if "cleo" in n["text"] and "free" in n["text"]]), 1)


class Req7RemindAndStartNow(IdleCtxBase):
    def test_7_next_and_report_print_start_now_dont_ask_first(self):
        a = self.add("first", only=["ada"])
        b = self.add("second", only=["ada"])
        out_next = eng.next_task("ada")
        self.assertIn("Start now, don't ask first.", out_next)
        out_rep = self.done("ada", a)
        self.assertIn(f"Task {b} ", out_rep)
        self.assertIn("Start now, don't ask first.", out_rep)

    def test_7_claude_remind_once_at_2m_after_handout_and_tell_lead_at_5m(self):
        a = self.add("work", only=["ada"])
        # Initial handout via next
        self.set("ada", "idle", 130, used=0)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])
        # Member runs eng next (starts task a), then stops idle without starting work
        self.now += 10
        eng.next_task("ada")
        self.set("ada", "idle", 0, used=20_000, session="sess-ada")
        self.round(110)
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])  # under 2 min
        # At 2 min idle with running task -> remind typed ONCE (initial handout does NOT block it)
        self.round(20)
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada"), loop.line("next", "ada")])
        # Still idle 3 min later (5 min total) -> lead told, no second remind
        self.round(180)
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada"), loop.line("next", "ada")])
        self.assertTrue(any("idle for 5 min with a task" in n["text"] for n in self.lead_notices()), self.lead_notices())

    def test_7_no_remind_with_open_question_shell_or_until(self):
        # Open QUESTION + running task -> NO remind
        q = self.add("q task", only=["ada"])
        self.gets("ada", q)
        eng.report("ada", q, "QUESTION", "which?")
        b = self.add("second", only=["ada"])
        self.gets("ada", b)
        self.set("ada", "idle", 130, used=20_000)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])

        # Background command (shell) -> NO remind
        c = self.add("shell task", only=["ben"])
        self.gets("ben", c)
        self.set("ben", "shell", 130, used=20_000)
        self.round()
        self.assertEqual(self.typed_to("ben"), [])

        # Active eng until -> NO remind
        d = self.add("until task", only=["cleo"])
        self.gets("cleo", d)
        eng.until("cleo", d, os.path.join(self.dir, "u.log"), ["DONE"], self.hhmm_at(30 * MIN))
        self.set("cleo", "idle", 130, used=20_000)
        self.round()
        self.assertEqual(self.typed_to("cleo"), [])


class Req8And9ActionableAndIdleOkHints(IdleCtxBase):
    def test_8_free_notice_and_idle_ok_skip_hold_not_before_dep_and_show_counts(self):
        run_t = self.add("running dep", level="high", only=["ada"], minutes=40)
        self.gets("ada", run_t)
        self.set("ada", "busy", 0, wrote=self.now)

        # Work waiting on an open look -> task depending on it waits for another task
        done_w = self.add("needs look work", level="medium", only=["ben"], needs_look=True, look_by=["dora"])
        self.gets("ben", done_w)
        self.done("ben", done_w)
        self.round()

        # 3 tasks on hold, 1 before its time, 1 waiting on running dep, 1 waiting on open look
        holds = [self.add(f"held {i}", level="low", hold="later") for i in range(3)]
        t_time = self.add("future job", level="low", only=["ada"], not_before=self.hhmm_at(60 * MIN))
        t_dep = self.add("after running", level="low", only=["ada"], after=[run_t])
        t_lookdep = self.add("after look", level="low", only=["ada"], after=[done_w])

        # 2 actionable tasks: one --only ada (low, P1 so lacks-decision triggers detailed give work),
        # one no --only (level high, blocked only by level for cleo)
        t_only = self.add("only ada low", level="low", priority=1, only=["ada"])
        t_level = self.add("high no only", level="high")

        # Keep ben and dora busy > 20 min so only cleo is free
        b_run = self.add("ben busy", level="medium", only=["ben"], minutes=40)
        eng.next_task("ben", b_run); self.set("ben", "busy", 0, wrote=self.now)
        d_run = self.add("dora busy", level="high", only=["dora"], minutes=40)
        eng.next_task("dora", d_run); self.set("dora", "busy", 0, wrote=self.now)

        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", loop.FREE_WAIT + 60)
        self.round()
        notes = [n["text"] for n in self.lead_notices() if "cleo free" in n["text"]]
        self.assertEqual(len(notes), 1, self.lead_notices())
        text = notes[0]
        self.assertIn(f"task {t_only}", text)
        self.assertIn(f"task {t_level}", text)
        self.assertIn("3 on hold, 3 later", text)
        for bad in (*holds, t_time, t_dep, t_lookdep):
            self.assertNotIn(f"task {bad}", text)

        # Same filter applies to of_idle_ok_tasks (shared via actionable_tasks)
        eng.idle_ok("lead", "cleo", self.hhmm_at(30 * MIN), "waiting")
        with eng.data() as db:
            hints = "\n".join(loop.of_idle_ok_tasks(db, eng.team(), loop.value(db, "states"), self.now))
        self.assertIn(f"task {t_only}", hints)
        self.assertIn(f"task {t_level}", hints)
        for bad in (*holds, t_time, t_dep, t_lookdep):
            self.assertNotIn(f"task {bad}", hints)

    def test_9_idle_ok_hint_never_wakes_lead_and_skips_free_or_20m_only_members(self):
        # dora is in group blue; ada, ben, cleo are in group red.
        eng.idle_ok("lead", "dora", self.hhmm_at(45 * MIN), "waiting")
        self.set("dora", "idle", 10 * MIN)

        # ada is FREE -> t_free must NOT appear even in a ride-along notice
        self.set("ada", "idle", 60)
        t_free = self.add("for free ada", level="low", only=["ada"])

        # ben is BUSY on a task due in 15 min (<= 20 min) -> t_soon must NOT appear
        b_short = self.add("ben 15m", level="medium", only=["ben"], minutes=15)
        eng.next_task("ben", b_short)
        self.set("ben", "busy", 0, wrote=self.now)
        t_soon = self.add("for soon ben", level="low", only=["ben"])

        # cleo is BUSY on a task due in 40 min (> 20 min) -> t_long qualifies to ride along
        c_long = self.add("cleo 40m", level="low", only=["cleo"], minutes=40)
        eng.next_task("cleo", c_long)
        self.set("cleo", "busy", 0, wrote=self.now)
        t_long = self.add("for busy cleo", level="low", only=["cleo"])

        # Group --only red: ada (in red) is free, so group task must NOT appear
        t_grp = self.add("for group red", level="low", only=["red"])

        # Alone, idle-ok hints NEVER wake the lead
        self.now += loop.LEAD_QUIET + 10
        self.round()
        self.assertEqual(self.lead_notices(), [])

        # Check ride-along on an unrelated QUESTION notice from cleo (keeping ben due in 15m and ada free)
        q_task = self.add("side q", level="low", only=["cleo"], side=True)
        eng.next_task("cleo", q_task)
        eng.report("cleo", q_task, "QUESTION", "which way?")
        self.round()
        notes = [n["text"] for n in self.lead_notices() if "which way?" in n["text"]]
        self.assertEqual(len(notes), 1, self.lead_notices())
        self.assertIn(f"idle-ok dora could do task {t_long}", notes[0])
        self.assertNotIn(f"task {t_free}", notes[0])
        self.assertNotIn(f"task {t_soon}", notes[0])
        self.assertNotIn(f"task {t_grp}", notes[0])

        # Pushing ben's due past 20 min makes t_soon eligible to ride along
        with eng.data() as db:
            eng.put(db, b_short, due=self.now + 25 * MIN)
            hints_25 = "\n".join(loop.of_idle_ok_tasks(db, eng.team(), loop.value(db, "states"), self.now))
        self.assertIn(f"task {t_soon}", hints_25)

        # Put ada busy > 20 min too (so t_grp also qualifies), and advance past LATER (30 min):
        # idle-ok hints STILL never send a notice by themselves!
        a_long = self.add("ada 60m", level="high", only=["ada"], minutes=60)
        eng.next_task("ada", a_long)
        self.set("ada", "busy", 0, wrote=self.now)
        self.set("ben", "busy", 0, wrote=self.now)
        self.set("cleo", "busy", 0, wrote=self.now)
        with eng.data() as db:
            eng.put(db, b_short, due=self.now + 60 * MIN)
            eng.put(db, c_long, due=self.now + 60 * MIN)
            hints_grp = "\n".join(loop.of_idle_ok_tasks(db, eng.team(), loop.value(db, "states"), self.now))
        self.assertIn(f"task {t_grp}", hints_grp)
        eng.idle_ok("lead", "dora", self.hhmm_at(45 * MIN), "still waiting")
        before_count = len(self.lead_notices())
        for _ in range(3):
            self.now += 11 * MIN
            self.set("ada", "busy", 0, wrote=self.now)
            self.set("ben", "busy", 0, wrote=self.now)
            self.set("cleo", "busy", 0, wrote=self.now)
            self.round()
        self.assertEqual(len(self.lead_notices()), before_count, self.lead_notices()[before_count:])


class EndToEndTmuxIdleCtx(test_send.SendStandIn):
    """Real fake_member.py in tmux for Claude Code and external (answer_send/type_line.py) members."""
    test_external_standin_full_lifecycle_ready_start_done_next = None
    test_send_runs_concurrently_without_blocking_other_members_or_db = None

    def setUp(self):
        super().setUp()
        self.later = 0
        real = time.time
        p = mock.patch("time.time", lambda: real() + self.later)
        p.start()
        self.addCleanup(p.stop)

    def got(self, who="ada"):
        p = os.path.join(self.dir, f"{who}.got")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().splitlines()

    def round(self, sec=0):
        self.later += sec
        loop.one_round()

    def rounds_log(self):
        p = os.path.join(self.team, "rounds.log")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return f.read().splitlines()

    def ext_member(self, who="ada", tokens="80000", how="", draft=""):
        if how:
            with open(os.path.join(self.dir, f"{who}.how"), "w", encoding="utf-8") as f:
                f.write(how)
        env = {"TOKENS": tokens}
        if draft:
            env["DRAFT"] = draft
        pane = self.ext_window(who, **env)
        st, snd = self.make_ext_scripts(who, pane)
        ans = [sys.executable, TYPE, "--dir", self.team, "--from", who]
        self.settings(lambda c: c["members"][who].update(pane=pane, state=st, send=snd, answer_send=ans))
        return pane

    def test_1_5_external_short_cache_clears_first_free_round_and_updates_status(self):
        self.ext_member("dora", tokens="80000")
        self.settings(lambda c: c["limits"].update(cache_minutes={"blue": 5}))
        a = self.add("blue task", only=["dora"])
        self.gets("dora", a)
        rep = os.path.join(self.dir, "dora-rep.md")
        with open(rep, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("dora", a, "DONE", "all good", rep)
        loop.mode("lead", "live")

        # First free round: /clear typed via answer_send (type_line.py), NO next, status becomes 0k
        self.round()
        self.until(lambda: self.got("dora") == ["/clear"], "external member did not receive /clear")
        self.until(lambda: self.read_text(os.path.join(self.dir, "dora.state")).startswith("idle 0 "))
        self.assertIn("dora:clear(no save, report is there", self.rounds_log()[-1])
        self.round(60)
        self.assertEqual(eng.status()["states"]["dora"]["used"], 0)
        self.assertEqual(self.got("dora"), ["/clear"])

        # Next task names the last report
        b = self.add("next blue", only=["dora"])
        out = eng.next_task("dora")
        self.assertIn(f"Your last report: {rep}", out)
        self.assertIn(f"Task {b} ", out)

    def test_2_external_untasked_work_after_report_saves_first(self):
        self.ext_member("dora", tokens="80000")
        self.settings(lambda c: c["limits"].update(cache_minutes={"blue": 60}))
        a = self.add("blue task", only=["dora"])
        self.gets("dora", a)
        rep = os.path.join(self.dir, "dora-rep-extra.md")
        with open(rep, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("dora", a, "DONE", "all good", rep)
        loop.mode("lead", "live")
        # Round 1: idle (< 10 min, 60 min cache) -> records idle state
        self.round()
        self.assertEqual(self.got("dora"), [])
        # Untasked work: dora goes busy then idle again
        with open(os.path.join(self.dir, "dora.state"), "w", encoding="utf-8") as f:
            f.write("busy 90000 90.0\n")
        self.round(30)
        with open(os.path.join(self.dir, "dora.state"), "w", encoding="utf-8") as f:
            f.write("idle 95000 90.0\n")
        eng.idle_ok("lead", "dora", time.strftime("%H:%M", time.localtime(time.time() + self.later + 30 * MIN)), "idle")
        self.round(30)
        self.assertEqual(self.got("dora"), [])
        self.round(51 * MIN)
        self.until(lambda: self.got("dora") == [loop.line("save", "dora")], f"expected save first, got {self.got('dora')}")
        self.assertIn("dora:save(", self.rounds_log()[-1])

    def test_5_claude_tmux_clear_updates_status_to_0k(self):
        pane = self.claude_window("ada")
        self.settings(lambda c: c["members"]["ada"].update(pane=pane))
        self.settings(lambda c: c["limits"].update(cache_minutes={"red": 8}))
        a = self.add("c task", only=["ada"])
        self.gets("ada", a)
        self.tmux("send-keys", "-t", pane, "work", "Enter")
        self.until(lambda: self.got("ada") == ["work"])
        self.until(lambda: loop.look(eng.team()["members"]["ada"], window.seats(eng.team()))["state"] == "idle")
        rep = os.path.join(self.dir, "ada-rep-0k.md")
        with open(rep, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("ada", a, "DONE", "ok", rep)
        eng.idle_ok("lead", "ada", time.strftime("%H:%M", time.localtime(time.time() + 30 * MIN)), "idle")
        loop.mode("lead", "live")
        self.round()
        self.until(lambda: self.got("ada") == ["work", "/clear"])
        self.assertIn("ada:clear(no save, report is there", self.rounds_log()[-1])
        self.round(60)
        self.assertEqual(eng.status()["states"]["ada"]["used"], 0)
        self.assertEqual(self.got("ada"), ["work", "/clear"])

    def test_6_draft_text_dialog_and_busy_type_nothing_claude_and_external(self):
        # Claude Code member with draft text, dialog, and busy state
        pane_c = self.claude_window("ada")
        self.settings(lambda c: c["members"]["ada"].update(pane=pane_c))
        self.settings(lambda c: c["limits"].update(cache_minutes={"red": 8}))
        a = self.add("c work", only=["ada"])
        self.gets("ada", a)
        self.tmux("send-keys", "-t", pane_c, "work", "Enter")
        self.until(lambda: self.got("ada") == ["work"])
        self.until(lambda: loop.look(eng.team()["members"]["ada"], window.seats(eng.team()))["state"] == "idle")
        rep = os.path.join(self.dir, "ada-rep.md")
        with open(rep, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("ada", a, "DONE", "ok", rep)
        eng.idle_ok("lead", "ada", time.strftime("%H:%M", time.localtime(time.time() + 30 * MIN)), "idle")
        loop.mode("lead", "live")

        # Half-typed text in Claude Code input line -> nothing typed, draft stays
        self.tmux("send-keys", "-t", pane_c, "-l", "half draft")
        self.until(lambda: "half draft" in self.tmux("capture-pane", "-p", "-t", pane_c))
        self.round()
        self.assertEqual(self.got("ada"), ["work"])
        cap_c = self.tmux("capture-pane", "-p", "-t", pane_c)
        self.assertIn("half draft", cap_c)
        self.assertNotIn("/clear", cap_c)

        # Claude Code busy -> nothing typed
        sfiles = glob.glob(os.path.join(self.dir, ".claude", "sessions", "*.json"))
        for sf in sfiles:
            with open(sf, encoding="utf-8") as f:
                sd = json.load(f)
            sd["status"] = "busy"
            with open(sf, "w", encoding="utf-8") as f:
                json.dump(sd, f)
        self.round(60)
        self.assertEqual(self.got("ada"), ["work"])

        # External member with half-typed draft text -> nothing typed, draft stays
        pane_e1 = self.ext_member("ben", tokens="80000", draft="my draft")
        self.settings(lambda c: c["limits"].update(cache_minutes={"red": 5, "blue": 5}))
        t_e1 = self.add("ext draft work", only=["ben"])
        self.gets("ben", t_e1)
        rep_e1 = os.path.join(self.dir, "ben-rep.md")
        with open(rep_e1, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("ben", t_e1, "DONE", "ok", rep_e1)
        self.round()
        self.assertEqual(self.got("ben"), [])
        cap_e1 = self.tmux("capture-pane", "-p", "-t", pane_e1)
        self.assertIn("my draft", cap_e1)
        self.assertNotIn("/clear", cap_e1)

        # External member with dialog -> nothing typed
        self.ext_member("dora", tokens="80000", how="dialog")
        b = self.add("ext work", only=["dora"])
        self.gets("dora", b)
        rep_b = os.path.join(self.dir, "dora-rep2.md")
        with open(rep_b, "w", encoding="utf-8") as f:
            f.write("done\n")
        eng.report("dora", b, "DONE", "ok", rep_b)
        self.round()
        self.assertEqual(self.got("dora"), [])

        # External member busy -> nothing typed
        busy_cmd = [sys.executable, "-c", "print('busy 80000 90.0')"]
        self.settings(lambda c: c["members"]["dora"].update(state=busy_cmd))
        self.round(60)
        self.assertEqual(self.got("dora"), [])

    def test_7_external_send_member_remind_at_2m_without_clear_and_tell_lead_at_5m(self):
        self.ext_member("ada", tokens="50000")
        a = self.add("work", only=["ada"])
        loop.mode("lead", "live")
        # Handout via send (/clear + next)
        self.round()
        nxt = loop.line("next", "ada")
        self.until(lambda: self.got("ada").count(nxt) == 1, "first handout did not arrive")
        # Wait for fake_member to finish running eng next and return to idle
        self.until(lambda: self.task(a)["state"] == "RUNNING"
                   and self.read_text(os.path.join(self.dir, "ada.state")).startswith("idle "),
                   "member did not start task and return to idle")
        self.assertEqual(self.got("ada").count("/clear"), 1)
        # Baseline idle round right after task start (idle = 0)
        with eng.data() as db:
            eng.put(db, a, changed=time.time())
            loop.value(db, "states", {"ada": dict(state="idle", since=time.time(), used=50_000)})

        # Under 2 min -> no remind
        self.round(60)
        self.assertEqual(self.got("ada").count(nxt), 1)

        # At 2 min -> remind typed ONCE via answer_send, WITHOUT a second /clear!
        self.round(70)
        self.until(lambda: self.got("ada").count(nxt) == 2, "remind did not arrive via answer_send")
        self.until(lambda: self.read_text(os.path.join(self.dir, "ada.state")).startswith("idle "),
                   "member did not return to idle after remind")
        self.assertEqual(self.got("ada").count("/clear"), 1)

        # 3 min later (5 min total) -> lead told, no third next
        self.round(180)
        self.assertEqual(self.got("ada").count(nxt), 2)
        with eng.data() as db:
            notes = eng.col(db, "SELECT text FROM notice WHERE types IS NULL")
        self.assertTrue(any("idle for 5 min with a task" in t for t in notes), notes)


if __name__ == "__main__":
    unittest.main()
