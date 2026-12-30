"""Pure tests for the migrated rules, with no team or database."""
from datetime import datetime
import unittest

import test_eng
from domain.clock import ClockTime, QuietWindow, wait_time
from domain.errors import No
from domain.member import Member
from domain.notice import notice
from domain.queue import TaskQueue
from domain.session import Freshness, Reading, SessionEvidence
from domain.task import Task, Report
from domain.timed import Trigger
from domain.values import ActionKind, FixedLine, TaskState


class SessionPolicy(unittest.TestCase):
    def test_complete_fixed_lines(self):
        line = "Run: python3 /tools/eng.py next --dir /work --from one"
        for exact in (line, "/rename one", "/clear", "/compact"):
            self.assertTrue(FixedLine.is_fixed(exact))
            for near in (" " + exact, exact + "\n", exact + " more"):
                self.assertFalse(FixedLine.is_fixed(near))
        for action in ("restart", "clear", "other"):
            self.assertFalse(FixedLine.is_fixed(line.replace("next", action)))

    def test_evidence_has_three_outcomes(self):
        original = SessionEvidence()
        for prompt, expected in ((None, Freshness.UNKNOWN), (False, Freshness.FRESH), (True, Freshness.USED)):
            item, status, ids = original.observe(Reading(20, "a", prompt=prompt))
            self.assertIs(status, expected)
            self.assertEqual(item.seen, 20)
            self.assertEqual(ids, ("a",) if prompt else ())
        self.assertEqual(original, SessionEvidence())

    def test_report_in_previous_session_survives_switch_and_resume(self):
        first = SessionEvidence(session="one", start=10, floor=10, seen=20)
        next_item, status, ids = first.observe(Reading(40, "two", started=30, prompt=False), latest=25)
        self.assertIs(status, Freshness.FRESH)
        self.assertEqual(ids, ("one",))
        _, status, _ = next_item.observe(Reading(50, "one", prompt=False), worked=ids)
        self.assertIs(status, Freshness.USED)
        _, status, ids = first.observe(Reading(40, "two", started=30, prompt=False), latest=35)
        self.assertIs(status, Freshness.USED)
        self.assertEqual(ids, ("two",))

    def test_switch_in_the_same_clock_tick_as_work_keeps_both_sessions_used(self):
        first = SessionEvidence(session="one", start=10, floor=10, seen=20)
        _, status, ids = first.observe(Reading(30, "two", prompt=False), latest=30)
        self.assertIs(status, Freshness.USED)
        self.assertEqual(ids, ("one", "two"))

    def test_observed_and_verified_resets_differ_without_a_session_id(self):
        item = SessionEvidence(start=10, floor=10, seen=20, prompted=True)
        self.assertIs(item.observe(Reading(40, prompt=False), sent=30)[1], Freshness.USED)
        self.assertIs(item.observe(Reading(40, prompt=False), reset=30)[1], Freshness.FRESH)

    def test_work_in_a_gap_and_missing_identity(self):
        first = SessionEvidence(session="one", start=10, floor=10, seen=20)
        item, status, ids = first.observe(Reading(40, "two", prompt=False), latest=25)
        self.assertIs(status, Freshness.UNKNOWN)
        self.assertEqual(ids, ("one",))
        self.assertIs(item.observe(Reading(45, "two", started=30, prompt=False), latest=25)[1], Freshness.FRESH)
        self.assertIs(first.observe(Reading(35, prompt=False))[1], Freshness.UNKNOWN)

    def test_resume_history_is_bounded(self):
        old = tuple(str(i) for i in range(64))
        _, status, ids = SessionEvidence().observe(Reading(40, "new", prompt=True), worked=old)
        self.assertIs(status, Freshness.USED)
        self.assertEqual(ids, old[1:] + ("new",))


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
