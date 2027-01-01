"""Monitor reads are bounded, and only a current result is applied."""
from dataclasses import asdict
from pathlib import Path
from threading import Event
import time
from unittest.mock import Mock

from test_eng import Case, eng
from domain.timed import Trigger
from engine import log_scans
from engine.event_queue import EventQueue, TimedEvents
from engine.log_scans import LogScans
from store.timed import TimedRepo
from store.timed_watch import Plan
import loop


class Bounds(Case):
    def setUp(self):
        super().setUp()
        self.release, self.scans = Event(), LogScans()
        self.addCleanup(self.release.set)

    def start(self, no, path, version=1):
        return self.scans.poll(no, version, path, 5, lambda: (self.release.wait(5), no)[1])

    def finish(self):
        self.release.set()
        for entry in list(self.scans.entries.values()):
            entry[3].result(5)

    def running(self): return sum(not entry[3].done() for entry in self.scans.entries.values())

    def test_one_read_for_each_monitor_and_limits_for_a_folder_and_all(self):
        for no in range(6):
            self.start(no, "/a/log")
            self.start(no, "/a/log")
        self.assertEqual(self.running(), log_scans.PER_FOLDER)
        self.assertTrue(self.scans.blocked(9, "/a/log"))
        for no in range(10, 20):
            self.start(no, f"/{no}/log")
        self.assertEqual(self.running(), log_scans.LIMIT)
        self.finish()
        self.assertFalse(self.scans.blocked(9, "/a/log"))

    def test_a_monitor_in_flight_is_blocked_and_not_read_twice(self):
        read = Mock(side_effect=lambda: self.release.wait(5))
        for _ in range(2):
            self.assertIsNone(self.scans.poll(1, 1, "/a/log", 5, read))
        self.assertTrue(self.scans.blocked(1, "/a/log"))
        self.finish()
        self.assertFalse(self.scans.blocked(1, "/a/log"))
        self.assertEqual(read.call_count, 1)

    def test_only_the_asked_version_is_returned(self):
        self.start(1, "/a/log")
        self.finish()
        self.assertEqual(self.start(1, "/a/log"), (5, 1))
        self.assertIsNone(self.start(1, "/a/log", version=2))

    def test_a_failed_read_is_raised_once(self):
        fail = Mock(side_effect=ValueError("bad"))
        self.scans.poll(1, 1, "/a/log", 5, fail)
        self.scans.entries[1][3].exception(5)
        with self.assertRaisesRegex(ValueError, "bad"):
            self.scans.poll(1, 1, "/a/log", 5, fail)
        self.assertNotIn(1, self.scans.entries)

    def test_a_finished_read_wakes_the_scheduler_once(self):
        queue = EventQueue()
        queue.set("later", time.monotonic() + .3)
        self.start(1, "/a/log")
        self.finish()
        self.assertEqual(queue.wait(scanned=self.scans.unseen), "scanned")
        self.scans.acknowledge()
        queue.set("later", time.monotonic() + .05)
        self.assertEqual(queue.wait(scanned=self.scans.unseen), "later")

    def test_a_monitor_that_is_being_read_is_not_due_again(self):
        events = TimedEvents(self.team, eng.team, 30)
        self.addCleanup(events.close)
        events.watch.refresh = lambda: False
        events.resources_changed = lambda: False
        events.watch.plan = Plan(active=(10,), monitors=((10, 1, "/a/log"),))
        runner = Mock(**{"jobs_ready.return_value": False, "watch_ready.return_value": False})
        for blocked, due in ((True, False), (False, True)):
            queue, runner.scan_blocked.return_value = EventQueue(), blocked
            events.probe(queue, runner, 100, 20)
            self.assertEqual("timed" in queue.deadlines, due)

    def test_a_read_that_began_before_the_end_still_counts(self):
        path = Path(self.team, "a.log")
        path.write_text("ready\n")
        with eng.data() as db:
            loop.value(db, "mode", "live")
            end = time.time() + 5
            no = TimedRepo(db).add("monitor", "sample", "lead", end - 5, dict(
                trigger=asdict(Trigger("now", "", until=end)), wake="always", log=str(path), pos=0, matches=["ready"]))
        runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        runner.background = LogScans()
        loop.run_timed(end - 1, runner)
        runner.background.entries[no][3].result(5)
        loop.run_timed(end + 60, runner)
        with eng.data() as db:
            self.assertEqual(TimedRepo(db).get(no)["count"], 1)

    def test_a_monitor_changed_before_the_write_lock_is_not_applied(self):
        path = Path(self.team, "a.log")
        path.write_text("ready\n")
        with eng.data() as db:
            loop.value(db, "mode", "live")
            no = TimedRepo(db).add("monitor", "sample", "lead", time.time() - 1, dict(
                trigger=asdict(Trigger("now", "")), wake="always", log=str(path), pos=0, matches=["ready"]))
        runner = loop.JobRunner(eng.folder(), loop.timed_notice, loop.machine_blocked)
        self.assertTrue(runner.pending(time.time(), loop.scan_log))
        with eng.data() as db:
            db.execute("UPDATE timed SET due = due - 1 WHERE id = ?", (no,))
            runner.tick(db, eng.team(), time.time(), True)
            self.assertEqual(TimedRepo(db).get(no)["count"], 0)
