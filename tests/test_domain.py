"""Pure tests for the migrated rules, with no team or database."""
from datetime import datetime
import unittest

import test_eng
from domain.clock import ClockTime, QuietWindow, wait_time
from domain.errors import No
from domain.member import Member
from domain.notice import notice
from domain.queue import TaskQueue
from domain.task import Task, Report
from domain.timed import Trigger
from domain.values import ActionKind, FixedLine, TaskState


class Domain(unittest.TestCase):
    def test_report_decisions(self):
        def result(state, kind, look=False, hold="", keep=False):
            task = Task(1, TaskState(state), "one", hold, look)
            report = Report.submitted(kind, "WAIT 09:00", "file", keep, False)
            return task.report(report, "one", "one")
        self.assertEqual(result("RUNNING", "QUESTION").stored, "WAIT")
        self.assertEqual(result("RED", "QUESTION").target, "RED")
        self.assertEqual(result("RUNNING", "NOGO", True).target, "RED")
        self.assertTrue(result("RUNNING", "GO", True).offer_next)
        self.assertIsNone(result("WAITS", "DONE", hold="pause").target)
        self.assertIsNone(result("DROPPED", "DONE").target)
        for args in (("RUNNING", "DONE", True), ("RUNNING", "GO"), ("DONE", "RED", False, "", True)):
            with self.assertRaises(No):
                result(*args)

    def test_time_and_deadline(self):
        now = datetime(2025, 12, 31, 23, 50).timestamp()
        self.assertEqual(Trigger("daily", "00:10").next_after(now), datetime(2026, 1, 1, 0, 10).timestamp())
        self.assertEqual(Trigger("at", "23:50").next_after(now), datetime(2026, 1, 1, 23, 50).timestamp())
        self.assertIsNone(Trigger("in", "5m", until=now + 60).next_after(now))
        self.assertEqual(Trigger("every", "5m").next_after(now, now - 910, 2), now + 290)
        self.assertIsNone(wait_time("WAIT 99:00"))
        quiet = QuietWindow.parse("23:10-05:20")
        self.assertTrue(quiet.contains(ClockTime(0, 30)))
        self.assertFalse(quiet.contains(ClockTime(5, 20)))

    def test_order_and_eligibility(self):
        m = Member("one", "red", ("low",), 5)
        self.assertEqual(m.rest_until(10, 200), 310)
        self.assertIsNone(m.rest_until(10, 310))
        self.assertIsNone(m.not_for("high", ["one"], []))
        self.assertIsNotNone(m.not_for("low", [], ["red"]))
        cfg = dict(levels=["low", "high"], members={"one": {"takes_first": ["high"]}})
        a = dict(id=1, priority=1, member=None, level="low", side=False)
        b = dict(a, id=2, level="high", priority=3)
        self.assertEqual(TaskQueue.pick_for([a, b], cfg, "one", {}, set()), b)
        a["member"] = "one"
        self.assertEqual(TaskQueue.pick_for([a, b], cfg, "one", {}, set()), a)

    def test_fixed_operands_and_action_marks(self):
        for action in ("restart", "yes", "free", "job"):
            with self.assertRaises(ValueError):
                FixedLine(action, "one")
        for unsafe in ("one two", "a\nb", ";"):
            with self.assertRaises(ValueError):
                FixedLine(ActionKind.RENAME, "one", name=unsafe)
        for mark, action in (("NOW", "next"), ("ACT", None), ("ACT", "invalid")):
            with self.assertRaises(ValueError):
                notice(mark, "key", "one", 1, "reason", "", action)

    def test_leases_keep_teams_and_holder_kinds_separate(self):
        from domain.machine import Lease, Machine
        local = Lease("one", "team", "project", "task", 2, 10)
        job = Lease("one", "team", "project", "job", 2, 10)
        other = Lease("one", "away", "project", "task", 2, None, True)
        self.assertIsNone(Machine("one", local, busy="in use").blocked("team", 2))
        self.assertIn("job 2", Machine("one", job).blocked("team", 2))
        self.assertIn("folder", Machine("one", other).blocked("team", 2))
        self.assertIn("held", Machine("one", hold="reserved").blocked("team", 2))
        self.assertIn("busy", Machine("one", busy="running").blocked("team", 2))
        self.assertTrue(local.is_overdue(11, True))
        self.assertFalse(other.is_overdue(11, True))
        self.assertTrue(other.is_overdue(11, False))
        with self.assertRaises(No):
            Lease("one", "team", "project", "job", 0, None)
