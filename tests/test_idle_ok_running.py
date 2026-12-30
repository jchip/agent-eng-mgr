"""Approved idle time during a running task."""
from datetime import datetime

from test_ctx import FakeLive
from test_eng import eng
import loop


class RunningIdleOk(FakeLive):
    def setUp(self):
        super().setUp()
        self.now = datetime(2025, 1, 15, 12).timestamp()
        self.job = self.add(only=["ada"])
        self.gets("ada", self.job)
        self.set("ada")
        eng.report("ada", self.job, "RED", "check failed", self.file, keep=True)
        eng.idle_ok("lead", "ada", "12:10", "waiting for results")
        self.assertIn("RED (going on)", str(self.round()))
        self.assertEqual(self.task(self.job)["state"], "RUNNING")

    def check_resumed(self):
        got = self.round()
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])
        self.assertIn("with a task, and no report", str(got))

    def test_both_reminders_resume_at_expiry(self):
        self.assertEqual(self.round(loop.REMIND), [])
        self.assertEqual(self.round(599 - loop.REMIND), [])
        self.now += 1
        self.check_resumed()

    def test_off_restores_both_reminders_immediately(self):
        self.assertEqual(self.round(loop.TELL), [])
        eng.idle_ok("lead", "ada", off=True)
        self.check_resumed()

    def test_other_member_is_still_reminded(self):
        other = self.add(only=["ben"])
        self.gets("ben", other)
        self.set("ben")
        got = self.round(loop.TELL)
        self.assertEqual(self.typed_to("ben"), [loop.line("next", "ben")])
        self.assertIn(f"ben task {other}: idle for", str(got))

    def test_answer_still_wakes_without_no_report_notice(self):
        eng.answer("lead", self.job, "continue")
        self.one(self.round(loop.TELL), "ACT", "ada", self.job, "its answer came")

    def test_restarting_answer_still_wakes_when_due(self):
        eng.report("ada", self.job, "QUESTION", "retry?")
        self.round()
        eng.answer("lead", self.job, "retry")
        eng.idle_ok("lead", "ada", "12:10", "waiting for results")
        self.one(self.round(loop.REMIND), "ACT", "ada", self.job, "its answer came")

    def test_log_match_still_wakes(self):
        eng.until("ada", self.job, self.file, ["finished"], "12:08")
        with open(self.file, "a") as log:
            log.write("finished\n")
        self.one(self.round(loop.TELL), "ACT", "ada", self.job, "matched")

    def test_timed_result_still_wakes(self):
        with eng.data() as db:
            loop.value(db, "timed_wakes", {"ada": "timed wake result"})
        self.one(self.round(loop.TELL), "ACT", "ada", None, "a timed result is ready")

    def test_hold_still_requests_stop(self):
        self.edit(self.job, hold="pause")
        self.one(self.round(loop.TELL), "ACT", "ada", self.job, "Run: eng stop")
