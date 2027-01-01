"""Resuming a side task and observing unattended assignments."""
import re
import time
from pathlib import Path
from unittest.mock import patch

import test_ctx
from test_eng import eng
import dash
import loop


class Resume(test_ctx.FakeLive):
    def setUp(self):
        super().setUp()
        carriers = patch("window.carriers", return_value={"%1": {"ada"}})
        carriers.start()
        self.addCleanup(carriers.stop)
        self.set("ada")

    def watch(self, task):
        log = Path(self.dir, "job.log")
        by = time.strftime("%H:%M", time.localtime(self.now + 25 * 60))
        eng.until("ada", task, str(log), ["DONE"], by)
        return log

    def side(self, priority=1):
        task = self.add(side=True, priority=priority, only=["ada"], machines=["bench"])
        self.gets("ada", task)
        self.watch(task).write_text("DONE\n")
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])
        return task

    def alerts(self):
        return [int(no) for n in self.lead_notices() for no in re.findall(r"task (\d+): nobody is working", n["text"])]

    def test_consumed_wait_precedes_lower_priority_until_another_wait(self):
        side = self.side()
        self.assertIn("WAIT ENDED", eng.next_task("ada"))
        later = self.add(priority=2, only=["ada"])
        self.round(180)
        out = eng.next_task("ada")
        self.assertIn(f"YOUR TASK\nTask {side} ", out)
        self.assertNotIn("WAIT ENDED", out)
        self.assertEqual(self.task(later)["state"], "READY")
        self.assertEqual(len(self.typed_to()), 1)
        self.assertEqual(self.used(), {"bench": side})
        self.watch(side)
        self.gets("ada", later)
        self.set("ada", "busy")
        self.round(601)
        self.assertEqual(self.alerts(), [])

    def test_pending_wait_precedes_equal_priority(self):
        side = self.side()
        other = self.add(priority=1, only=["ada"])
        self.gets("ada", side)
        self.assertEqual(self.task(other)["state"], "READY")

    def test_higher_priority_main_and_busy_member(self):
        side = self.side(2)
        main = self.add(priority=1, only=["ada"])
        self.gets("ada", main)
        self.set("ada", "busy")
        self.round()
        self.round(600)
        self.assertEqual(self.alerts(), [side])
        self.gets("ada", main)
        self.assertEqual(self.task(side)["state"], "RUNNING")

    def test_pending_and_handled_wait_without_work(self):
        side = self.side()
        self.round(599)
        self.assertEqual(self.alerts(), [])
        self.round(1)
        self.round(60)
        self.assertEqual(self.alerts(), [side])
        self.assertIn("nobody is working", eng.status()["plain"]["ada"])
        self.assertIn("nobody is working", eng.screen(eng.status()))
        self.assertIn("nobody is working", dash.plain(dash.picture(dash.snapshot(), 95, 35, self.now)))
        self.assertEqual(self.task(side)["state"], "RUNNING")
        self.gets("ada", side)
        self.assertNotIn("nobody is working", eng.screen(eng.status()))
        self.round()
        self.round(600)
        self.assertEqual(self.alerts(), [side, side])

    def test_main_busy_resets_observation(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round()
        self.round(599)
        self.assertEqual(self.alerts(), [])
        self.set("ada", "busy")
        self.round(1)
        self.round(601)
        self.assertEqual(self.alerts(), [])
        self.set("ada")
        self.round()
        self.round(600)
        self.assertEqual(self.alerts(), [task])

    def test_running_main_stays_first_then_consumed_side_beats_equal_work(self):
        main = self.add(only=["ada"])
        self.gets("ada", main)
        side = self.add(only=["ada"], priority=1, side=True)
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        self.watch(side).write_text("DONE\n")
        self.round()
        other = self.add(only=["ada"], priority=1)
        self.gets("ada", main)
        self.set("ada", "busy")
        self.round(600)
        self.assertEqual(self.alerts(), [side])
        self.assertIn(f"YOUR TASK\nTask {side} ", self.done("ada", main))
        self.assertEqual(self.task(other)["state"], "READY")

    def test_new_start_does_not_inherit_old_wait_or_warning(self):
        side = self.side()
        self.gets("ada", side)
        self.round(600)
        self.assertEqual(self.alerts(), [side])
        self.edit(side, state="WAITS")
        self.edit(side, state="READY")
        self.gets("ada", side)
        self.assertNotIn("nobody is working", eng.screen(eng.status()))
        self.add(priority=2, only=["ada"])
        self.gets("ada", side)

    def test_busy_resumed_side_clears_warning_and_rearms(self):
        side = self.side()
        self.gets("ada", side)
        self.round(600)
        self.assertEqual(self.alerts(), [side])
        self.set("ada", "busy")
        self.round()
        self.assertNotIn("nobody is working", eng.screen(eng.status()))
        self.set("ada")
        self.round()
        self.round(599)
        self.assertEqual(self.alerts(), [side])
        self.round(1)
        self.assertEqual(self.alerts(), [side, side])

    def test_active_wait_then_pending_wake_while_busy(self):
        side = self.add(side=True, only=["ada"])
        self.gets("ada", side)
        log = self.watch(side)
        self.round(601)
        self.assertEqual(self.alerts(), [])
        self.set("ada", "busy")
        log.write_text("DONE\n")
        self.round()
        self.round(599)
        self.assertEqual(self.alerts(), [])
        self.round(1)
        self.assertEqual(self.typed_to(), [])
        self.assertEqual(self.alerts(), [side])
        self.set("ada")
        self.round()
        self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")])

    def test_report_restarts_the_clock_for_its_task(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.round(599)
        self.done("ada", task, "GREEN")
        self.round(599)
        self.assertEqual(self.alerts(), [])
        self.round(1)
        self.assertEqual(self.alerts(), [task])

    def test_busy_time_follows_latest_handout_even_with_two_running_tasks(self):
        main = self.add(only=["ada"])
        self.gets("ada", main)
        side = self.add(only=["ada"], side=True)
        self.assertIn(f"Task {side} ", eng.next_task("ada"))
        self.set("ada", "busy")
        self.round(600)
        self.assertEqual(self.alerts(), [main])
        self.assertEqual(eng.status()["plain"]["ada"], f"works on task {side}")
        self.gets("ada", main)
        self.round()
        self.round(600)
        self.assertEqual(self.alerts(), [main, side])
        self.assertEqual(eng.status()["plain"]["ada"], f"works on task {main}")

    def test_ended_wait_invalidates_an_earlier_ready_assignment(self):
        side = self.add(only=["ada"], priority=1, side=True)
        self.gets("ada", side)
        log = self.watch(side)
        other = self.add(only=["ada"], priority=2)
        self.round(180)
        with eng.data() as db:
            self.assertTrue(eng.member_free(db, eng.team(), "ada", eng.get(db, other), None, {}))
            self.assertEqual(loop.value(db, "ready_assignments")["ada"]["task"], other)
        log.write_text("DONE\n")
        self.round(1)
        with eng.data() as db:
            self.assertFalse(eng.member_free(db, eng.team(), "ada", eng.get(db, other), None, {}))
            self.assertNotIn("ada", loop.value(db, "ready_assignments") or {})
        self.gets("ada", side)
        self.assertEqual(self.task(other)["state"], "READY")

    def test_fresh_side_precedes_equal_and_lower_work(self):
        side = self.add(side=True, only=["ada"], priority=2, machines=["bench"])
        self.gets("ada", side)
        lower = self.add(only=["ada"], priority=3)
        self.gets("ada", side)
        equal = self.add(only=["ada"], priority=2)
        self.round(180)
        self.assertEqual(self.typed_to(), [])
        self.gets("ada", side)
        self.assertEqual(self.used(), {"bench": side})
        self.gets("ada", self.add(only=["ada"], priority=1))
        self.assertEqual([self.task(n)["state"] for n in (lower, equal)], ["READY", "READY"])

    def test_approved_idle_after_match_expires(self):
        side = self.side()
        self.gets("ada", side)
        until = time.strftime("%H:%M", time.localtime(self.now + 1200))
        eng.idle_ok("lead", "ada", until, "waiting for results")
        self.round(600)
        self.assertEqual(self.alerts(), [])
        other = self.add(only=["ada"], priority=2)
        with eng.data() as db:
            self.assertTrue(eng.member_free(db, eng.team(), "ada", eng.get(db, other), None, {}))
        self.round(601)
        self.gets("ada", side)
        self.assertEqual(self.task(other)["state"], "READY")

    def test_timer_keeps_side_waiting_until_expiry(self):
        side = self.add(side=True, only=["ada"], priority=1)
        self.gets("ada", side)
        self.set("ada", timer_end=self.now + 900)
        self.round(600)
        self.assertEqual(self.alerts(), [])
        other = self.add(only=["ada"], priority=2)
        with eng.data() as db:
            self.assertTrue(eng.member_free(db, eng.team(), "ada", eng.get(db, other), None, {}))
        self.now += 300
        self.gets("ada", side)

    def test_waiting_screen_is_distinct_from_an_open_dialog(self):
        side = self.add(side=True, only=["ada"], priority=1)
        self.gets("ada", side)
        self.set("ada", "waiting")
        self.round(601)
        self.assertEqual(self.alerts(), [])
        other = self.add(only=["ada"], priority=2)
        with eng.data() as db:
            self.assertTrue(eng.member_free(db, eng.team(), "ada", eng.get(db, other), None, {}))
        self.set("ada", "waiting", dialog="confirm")
        self.round()
        self.gets("ada", side)
        self.assertEqual(self.typed_to(), [])

    def test_idle_approval_hides_warning_and_allows_new_work_immediately(self):
        side = self.add(only=["ada"], priority=1, side=True)
        self.gets("ada", side)
        self.round(600)
        self.assertEqual(self.alerts(), [side])
        until = time.strftime("%H:%M", time.localtime(self.now + 1200))
        eng.idle_ok("lead", "ada", until, "waiting for results")
        self.assertNotIn("nobody is working", eng.screen(eng.status()))
        self.gets("ada", self.add(only=["ada"], priority=2))
