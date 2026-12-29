"""1037: eng-managed start times (later), timed task preparation (1b), timer detection (2),
--quiet (2b), unchanged check repeat (3), mostly-waits suppression (4), out context clear (5),
and external /clear guard with optional restart (6)."""
import json, os, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_ctx import FakeLive
from test_checks import CONTROL_SCRIPT
from test_loop import Loop
import loop, window

TYPE = os.path.join(ROOT, "eng", "type_line.py")
MIN = 60

# Anonymized real saved screen with a long timer (> 5 min).
SCREEN_LONG_TIMER = """
  Code and tests are written on branch feat-1.
  Waiting until after 00:40 before running tests.
>
  ● [23:11:59] 1h 29m timer running
╭─ READY  main  Model  ~/project
╰─ last done 11:12 PM  ctx 44.5% (466.3K/1.0M)  5H 81.4%
"""

# Anonymized real saved screen with a short timer (<= 5 min).
SCREEN_SHORT_TIMER = """
  Waiting 3m before checking build log.
>
  ● [00:37:40] 3m 20s timer running
╭─ READY  main  Model  ~/project
╰─ last done 00:37 AM  ctx 18.0% (180.0K/1.0M)  5H 90.0%
"""

# Anonymized screen of a member waiting on its own build/test (no timer line).
SCREEN_BUILD_SHELL = """
  Running test suite in background task.
>
╭─ READY  main  Model  ~/project
╰─ last done 00:41 AM  ctx 25.0% (250.0K/1.0M)  5H 88.0%
"""


class Timer1037Base(FakeLive):
    def setUp(self):
        super().setUp()
        p = mock.patch("time.time", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def set(self, who, state="idle", ago=0, **more):
        m = eng.team()["members"].get(who, {})
        if m.get("state"):
            super(FakeLive, self).set(who, state, ago, **more)
        else:
            more.setdefault("asked", self.now - 30)
            super().set(who, state, ago, **more)

    def fresh_file(self, name="state.md", body="state summary\n", mtime=None):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        at = self.now if mtime is None else mtime
        os.utime(p, (at, at))
        return p

    def hhmm_at(self, offset_sec):
        return time.strftime("%H:%M", time.localtime(self.now + offset_sec))

    def set_limits(self, **kw):
        cfg = eng.team()
        cfg.setdefault("limits", {}).update(kw)
        eng.config("lead", json.dumps(cfg))

    def row(self, no):
        with eng.data() as db:
            return dict(eng.get(db, no))

    def make_script(self, name, code):
        p = os.path.join(self.dir, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write(code)
        return p


class TestScreenTimerParsing(unittest.TestCase):
    def test_parse_real_anonymized_screens(self):
        # 23:12:00 local time on a fixed day
        now = time.mktime((2026, 12, 28, 23, 12, 0, 0, 0, -1))
        end = window.parse_timer_line(SCREEN_LONG_TIMER, now=now)
        self.assertIsNotNone(end)
        # 23:11:59 + 1h 29m = 00:40:59 (~89 min remaining)
        self.assertGreater(end - now, 88 * 60)
        self.assertLess(end - now, 90 * 60)

        # Short timer: 00:37:45 local time, 3m 20s from 00:37:40 -> ~195s (<= 5 min)
        now_short = time.mktime((2026, 12, 29, 0, 37, 45, 0, 0, -1))
        end_short = window.parse_timer_line(SCREEN_SHORT_TIMER, now=now_short)
        self.assertIsNotNone(end_short)
        self.assertLessEqual(end_short - now_short, loop.TIMER_MIN)

        # Build/test shell with no timer line -> None
        self.assertIsNone(window.parse_timer_line(SCREEN_BUILD_SHELL, now=now))


class TestReq1LaterAnd2bQuiet(Timer1037Base):
    def test_1_later_checks_state_clears_frees_member_and_resumes_with_state_file(self):
        a = self.add("timed work", only=["ada", "ben"])
        other = self.add("side work", only=["ada"])
        self.gets("ada", a)
        # Missing, empty, and stale state files are refused.
        self.no("missing or empty", eng.later, "ada", a, self.hhmm_at(30 * MIN), os.path.join(self.dir, "nope.md"))
        empty = self.fresh_file("empty.md", "")
        self.no("missing or empty", eng.later, "ada", a, self.hhmm_at(30 * MIN), empty)
        stale = self.fresh_file("stale.md", "old\n", mtime=self.now - loop.LATER - 60)
        self.no("older than", eng.later, "ada", a, self.hhmm_at(30 * MIN), stale)

        # Valid later: takes task off ada, returns to READY with not_before, clears ada's context.
        state = self.fresh_file("state-a.md", "done part 1, run tests at HH:MM\n")
        target_hm = self.hhmm_at(30 * MIN)
        out = eng.later("ada", a, target_hm, state)
        self.assertIn("deferred task", out)
        self.assertEqual(self.row(a)["state"], "READY")
        self.assertIsNone(self.row(a)["member"])
        self.assertIsNotNone(self.row(a)["not_before"])

        # Loop clears ada's context without confusing next unrelated task with task a's state file.
        self.set("ada", "idle", 0, used=150_000)
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/clear"])

        # In between, ada is free and gets other fitting work.
        nxt = eng.next_task("ada")
        self.assertIn(f"Task {other}", nxt)
        self.assertNotIn("Read your handoff first", nxt)
        rep_other = self.fresh_file("rep-other.md", "done\n")
        eng.report("ada", other, "DONE", "done", rep_other)

        # Before time: neither ada nor ben can get task a.
        self.assertIn("NO TASK FITS", eng.next_task("ada"))
        self.assertIn("NO TASK FITS", eng.next_task("ben"))

        # Time arrives (survives DB reload): ada gets task a back with state file named.
        self.now += 31 * MIN
        resumed = eng.next_task("ada")
        self.assertIn(f"Task {a}", resumed)
        self.assertIn(f"Continue from state file: {state}", resumed)

    def test_1_later_resumes_on_another_member_if_first_is_busy(self):
        a = self.add("timed work", only=["ada", "ben"])
        b = self.add("busy work", only=["ada"])
        self.gets("ada", a)
        state = self.fresh_file("state-a.md", "ready for tests\n")
        eng.later("ada", a, self.hhmm_at(15 * MIN), state)
        self.gets("ada", b)
        self.now += 16 * MIN
        resumed = eng.next_task("ben")
        self.assertIn(f"Task {a}", resumed)
        self.assertIn(f"Continue from state file: {state}", resumed)

    def test_1_edit_not_before_on_running_task_and_2b_quiet(self):
        self.no("not a quiet window", eng.change, "lead", None, {"title": "q", "kind": "code", "quiet": "bad"})
        self.no("not a quiet window", eng.change, "lead", None, {"title": "q", "kind": "code", "quiet": "25:00-01:00"})
        eng.change("lead", None, {"title": "quiet job", "kind": "code", "only": ["ada"], "quiet": "23:00-00:40"})
        nxt = eng.next_task("ada")
        self.assertIn("Quiet: 23:00-00:40", nxt)
        self.assertIn("Quiet time 23:00-00:40", nxt)
        self.assertIn("later", nxt)
        # Lead can also set --not-before on a running task.
        eng.change("lead", 1, {"not_before": self.hhmm_at(20 * MIN)})
        self.assertIsNotNone(self.row(1)["not_before"])


class TestReq1bPrepareTimed(Timer1037Base):
    def test_1b_prepare_config_bounds(self):
        cfg = eng.team()
        cfg["limits"]["prepare_minutes"] = 1
        self.no("must be 2 to 5", eng.config, "lead", json.dumps(cfg))
        cfg["limits"]["prepare_minutes"] = 6
        self.no("must be 2 to 5", eng.config, "lead", json.dumps(cfg))
        cfg["limits"]["prepare_minutes"] = 3
        eng.config("lead", json.dumps(cfg))
        self.assertEqual(eng.team()["limits"]["prepare_minutes"], 3)

    def test_1b_reserves_free_member_and_blocks_other_tasks(self):
        # Timed P1 task due in 4 minutes, previous member ada is free.
        timed = self.add("timed P1", priority=1, only=["ada", "ben"], not_before=self.hhmm_at(4 * MIN))
        other = self.add("other P2", priority=2, only=["ada"])
        self.set("ada", "idle", 5 * MIN)
        self.set("ben", "idle", 5 * MIN)
        self.round()
        # ada (or ben) is reserved for timed; reserved member cannot take other.
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertIn(str(timed), res)
        holder = res[str(timed)]["member"]
        if holder == "ada":
            self.assertIn("reserved for task", eng.next_task("ada"))
        # Advance past due time -> reserved member gets timed task, never twice.
        self.now += 5 * MIN
        self.round()
        got = eng.next_task(holder)
        self.assertIn(f"Task {timed}", got)
        self.assertEqual(self.row(timed)["state"], "RUNNING")
        self.assertNotIn(f"Task {timed}", eng.next_task("ben" if holder == "ada" else "ada"))

    def test_1b_busy_scoring_stop_once_and_1min_late_warning(self):
        # Both ada and ben are busy with P2 tasks. ben has a report written & less time left -> ben chosen.
        t_ada = self.add("long P2", priority=2, only=["ada"], minutes=60)
        t_ben = self.add("short P2", priority=2, only=["ben"], minutes=10)
        self.gets("ada", t_ada)
        self.gets("ben", t_ben)
        rep = self.fresh_file("ben-prog.md", "almost done\n")
        eng.report("ben", t_ben, "GREEN", "almost done", rep)
        # Add P1 timed task due in 4 minutes for ada or ben.
        timed = self.add("urgent timed", priority=1, only=["ada", "ben"], not_before=self.hhmm_at(4 * MIN))
        # ben is busy -> NOT asked while busy; reserved only.
        self.set("ada", "busy", 0, wrote=self.now)
        self.set("ben", "busy", 0, wrote=self.now)
        self.round()
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertEqual(res[str(timed)]["member"], "ben")
        self.assertEqual(self.typed_to("ben"), [])

        # ben reaches turn end (idle) -> gets ONE fixed stop line.
        self.set("ben", "idle", 0)
        self.round(60)
        self.assertEqual(self.typed_to("ben"), [loop.line(loop.STOP, "ben")])
        self.assertIn(f"later", eng.stop_msg("ben"))
        self.assertIn(f"{t_ben} now --file", eng.stop_msg("ben"))

        # Next round: ben is NOT asked a second time.
        self.round(60)
        self.assertEqual(self.typed_to("ben").count(loop.line(loop.STOP, "ben")), 1)

        # Within 1 minute of due time, ben is still on t_ben -> lead gets ONE NOW notice.
        self.set("ben", "busy", 0, wrote=self.now)
        got = self.round(90)
        self.assertTrue(any(f"timed task {timed}" in x[3] and "ben" in x[3] and f"task {t_ben}" in x[3] for x in got), got)

        # Equal or lower priority timed task does NOT reserve/stop a busy member.
        timed_p2 = self.add("equal P2 timed", priority=2, only=["ada"], not_before=self.hhmm_at(4 * MIN))
        self.round(10)
        with eng.data() as db:
            res2 = loop.value(db, "reservations") or {}
        self.assertNotIn(str(timed_p2), res2)


class TestReq2TimerAndReq4MostlyWaits(Timer1037Base):
    def test_2_long_timer_asks_later_once_short_timer_and_shell_untouched(self):
        a = self.add("work a", only=["ada"])
        b = self.add("work b", only=["ben"])
        c = self.add("work c", only=["cleo"])
        self.gets("ada", a)
        self.gets("ben", b)
        self.gets("cleo", c)
        # ada: timer 30 min away (> 5 min) -> asked once to use later.
        self.set("ada", "shell", 60, used=120_000, timer_end=self.now + 30 * MIN)
        # ben: timer 3 min away (<= 5 min) -> untouched.
        self.set("ben", "shell", 60, used=120_000, timer_end=self.now + 3 * MIN)
        # cleo: shell without timer (running build/test) -> untouched.
        self.set("cleo", "shell", 60, used=120_000)

        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line(loop.LATER_CMD, "ada")])
        self.assertEqual(self.typed_to("ben"), [])
        self.assertEqual(self.typed_to("cleo"), [])
        # Second round: ada is NOT asked a second time.
        self.round(60)
        self.assertEqual(self.typed_to("ada").count(loop.line(loop.LATER_CMD, "ada")), 1)
        self.assertIn(f"{a} HH:MM --file", eng.later("ada"))

    def test_2_saved_state_while_sleeping_defers_and_clears(self):
        a = self.add("work a", only=["ada"])
        self.gets("ada", a)
        state = self.fresh_file("saved-a.md", "saved progress\n")
        loop.save("ada", state)
        end_ts = self.now + 40 * MIN
        self.set("ada", "idle", 0, used=140_000, timer_end=end_ts)
        self.round()
        self.assertEqual(self.row(a)["state"], "READY")
        self.assertIsNone(self.row(a)["member"])
        self.assertAlmostEqual(self.row(a)["not_before"], end_ts, delta=1)
        self.assertIn("/clear", self.typed_to("ada"))

    def test_4_mostly_waits_suppressed_for_known_wait_time(self):
        a = self.add("known timer", only=["ada"])
        b = self.add("known not_before", only=["ben"])
        self.gets("ada", a)
        self.gets("ben", b)
        eng.change("lead", b, {"not_before": self.hhmm_at(60 * MIN)})
        self.set("ada", "shell", 0, timer_end=self.now + 60 * MIN)
        self.set("ben", "idle", 0)
        for _ in range(loop.WAIT_ROUNDS + 2):
            self.round(60)
        with eng.data() as db:
            batch = loop.value(db, "batch") or []
        self.assertFalse(any(x["key"].startswith("mostly_waits ") for x in batch), batch)


class TestReq3CheckUnchangedRepeat(Loop):
    def _setup_check(self, name, initial):
        script = os.path.join(self.dir, f"check_{name}.py")
        with open(script, "w", encoding="utf-8") as f:
            f.write(CONTROL_SCRIPT)
        ctrl = os.path.join(self.dir, f"ctrl_{name}.json")
        dump = os.path.join(self.dir, f"dump_{name}.json")
        with open(ctrl, "w", encoding="utf-8") as f:
            json.dump(initial, f)
        cfg = eng.team()
        cfg.setdefault("checks", []).append(
            {"name": name, "run": [sys.executable, script, ctrl, dump], "every": 60, "timeout": 10}
        )
        eng.config("lead", json.dumps(cfg))
        return ctrl

    def test_3_unchanged_check_line_told_once_then_every_20_min_even_if_key_changes(self):
        ctrl = self._setup_check("watcher", {
            "mode": "ok",
            "out": {"tell": [{"key": "k1", "text": "queue still open", "now": True}]},
        })
        # First time: told at once.
        got = self.round()
        self.assertEqual(len(got), 1)
        self.assertIn("queue still open", got[0][3])

        # Every 2 min with a changing key but unchanged line: suppressed for 20 min.
        for i in range(2, 10):
            with open(ctrl, "w", encoding="utf-8") as f:
                json.dump({"mode": "ok", "out": {"tell": [{"key": f"k{i}", "text": "queue still open", "now": True}]}}, f)
            self.assertEqual(self.round(120), [])

        # At 20 min total (2*8 = 16 min so far, + 5 min = 21 min): told once again.
        with open(ctrl, "w", encoding="utf-8") as f:
            json.dump({"mode": "ok", "out": {"tell": [{"key": "k10", "text": "queue still open", "now": True}]}}, f)
        got2 = self.round(5 * MIN)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("queue still open", got2[0][3])

        # Changed line is told immediately even within 20 min.
        with open(ctrl, "w", encoding="utf-8") as f:
            json.dump({"mode": "ok", "out": {"tell": [{"key": "k11", "text": "queue grew to 3", "now": True}]}}, f)
        got3 = self.round(60)
        self.assertEqual(len(got3), 1, got3)
        self.assertIn("queue grew to 3", got3[0][3])


class TestReq5OutContextClear(Timer1037Base):
    def test_5_out_clears_once_after_last_turn_and_leaves_alone(self):
        a = self.add("last review", only=["ada"])
        self.gets("ada", a)
        rep = self.fresh_file("rep-a.md", "review done\n")
        eng.report("ada", a, "DONE", "reviewed", rep)

        # Mark ada out while still busy -> never clears while busy, and new task b stays READY.
        eng.out("lead", "ada", "done for today")
        b = self.add("next job", only=["ada"])
        self.set("ada", "busy", 0, used=132_000, wrote=self.now)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])

        # ada finishes its turn (idle) with fresh report -> direct clear once, no next task.
        self.set("ada", "idle", 0, used=132_000)
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/clear"])
        self.assertEqual(self.row(b)["state"], "READY")

        # Subsequent rounds: left alone even if context stays high (never clears twice).
        self.set("ada", "idle", 60, used=132_000)
        self.round(60)
        self.assertEqual(self.typed_to("ada"), ["/clear"])

    def test_5_out_without_report_saves_first_then_clears_once(self):
        eng.out("lead", "ben", "done")
        self.set("ben", "idle", 0, used=132_000)
        self.round()
        self.assertEqual(self.typed_to("ben"), [loop.line(loop.SAVE, "ben")])
        handoff = self.fresh_file("ben-out.md", "notes\n")
        loop.save("ben", handoff)
        self.round(60)
        self.assertEqual(self.typed_to("ben"), [loop.line(loop.SAVE, "ben"), "/clear"])
        self.round(60)
        self.assertEqual(self.typed_to("ben"), [loop.line(loop.SAVE, "ben"), "/clear"])

    def test_5_out_keep_context_skips_clear(self):
        a = self.add("work", only=["ada"])
        self.gets("ada", a)
        rep = self.fresh_file("rep-a.md", "done\n")
        eng.report("ada", a, "DONE", "done", rep)
        eng.out("lead", "ada", "paused", keep_context=True)
        self.set("ada", "idle", 0, used=132_000)
        self.round()
        self.assertEqual(self.typed_to("ada"), [])


class TestReq6ExternalClearGuardAndRestart(Timer1037Base):
    def _setup_external(self, with_restart=False):
        send_log = os.path.join(self.dir, "sent.log")
        restart_log = os.path.join(self.dir, "restart.log")
        send_script = self.make_script("fake_send.py", (
            "import sys\n"
            "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
            "    f.write(sys.stdin.read())\n"
            "print('ok')\n"
        ))
        restart_script = self.make_script("fake_restart.py", (
            "import sys\n"
            "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
            "    f.write('restarted\\n')\n"
            "print('restarted')\n"
        ))
        cfg = eng.team()
        m = cfg["members"]["dora"]
        m["state"] = [sys.executable, "-c", "print('idle 0 50')"]
        m["send"] = [sys.executable, send_script, send_log]
        m["answer_send"] = [sys.executable, send_script, send_log]
        if with_restart:
            m["restart"] = [sys.executable, restart_script, restart_log]
        eng.config("lead", json.dumps(cfg))
        return send_log, restart_log

    def _sent(self, path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [x.strip() for x in f if x.strip()]

    def test_6_external_clear_blocked_by_shell_or_timer_asks_end_wait_once_then_tells_lead(self):
        send_log, _ = self._setup_external(with_restart=False)
        handoff = self.fresh_file("h-dora.md", "handoff\n")
        loop.save("dora", handoff)
        # External member has shell (running command / timer) -> MUST NOT send /clear!
        self.set("dora", "shell", 0, used=150_000, timer_end=self.now + 20 * MIN)
        self.round()
        sent = self._sent(send_log)
        self.assertNotIn("/clear", sent)
        self.assertEqual(sent, [loop.line(loop.END_WAIT, "dora")])

        # Still blocked next round -> tells lead NOW, never sends /clear, never repeats end-wait.
        got = self.round(60)
        self.assertNotIn("/clear", self._sent(send_log))
        self.assertEqual(self._sent(send_log), [loop.line(loop.END_WAIT, "dora")])
        self.assertTrue(any("cannot clear dora" in x[3] for x in got), got)

        # Once timer & shell are gone (state == idle, no timer_end) -> /clear runs.
        self.set("dora", "idle", 0, used=150_000)
        self.round(60)
        self.assertIn("/clear", self._sent(send_log))

    def test_6_external_restart_command_used_when_configured(self):
        send_log, restart_log = self._setup_external(with_restart=True)
        handoff = self.fresh_file("h-dora.md", "handoff\n")
        loop.save("dora", handoff)
        self.set("dora", "shell", 0, used=150_000, timer_end=self.now + 20 * MIN)
        self.round()
        self.assertNotIn("/clear", self._sent(send_log))
        self.assertEqual(self._sent(restart_log), ["restarted"])
        # Saved handoff consumed after restart.
        with eng.data() as db:
            self.assertNotIn("dora", loop.value(db, "saved") or {})


if __name__ == "__main__":
    unittest.main()
