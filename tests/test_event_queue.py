"""Deadline queue and change detection on a temporary team."""
from concurrent.futures import Future
import fcntl
import json
from dataclasses import asdict
from pathlib import Path
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import loop
from domain.timed import Trigger
from engine.event_queue import EventQueue, TimedEvents
from store import timed_watch
from store.timed import TimedRepo


class Queue(unittest.TestCase):
    def test_replace_discard_and_wait_for_the_earliest_event(self):
        clock = [2]
        queue = EventQueue()
        queue.set("round", 16)
        queue.set("timed", 8)
        queue.set("timed", 4)
        queue.set("probe", 3)
        queue.set("probe", None)
        with patch("time.monotonic", side_effect=lambda: clock[0]), \
             patch("time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)) as sleep:
            self.assertEqual(queue.wait(), "timed")
            self.assertEqual(queue.wait(), "round")
            self.assertEqual(clock[0], 16)
            self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 12])

    def test_ready_result_wakes_early_but_due_work_goes_first(self):
        queue = EventQueue()
        queue.set("round", 20)
        queue.set("timed", 10)
        finished = Future()
        finished.set_result("sample")
        with patch("time.monotonic", return_value=10), patch("time.sleep") as sleep:
            self.assertEqual(queue.wait(observed=finished), "timed")
            self.assertEqual(queue.wait(observed=finished), "observed")
        sleep.assert_not_called()
        self.assertEqual(queue.deadlines, {"round": 20})


    def test_one_ready_channel_wakes_while_another_worker_is_pending(self):
        queue = EventQueue()
        queue.set("round", 20)
        observation, delivery = Future(), Future()
        delivery.set_result(None)
        with patch("time.monotonic", return_value=10), patch(
                "engine.event_queue.wait", return_value=type("Done", (), {"done": {delivery}})()) as wait:
            self.assertEqual(queue.wait(observed=observation, delivery={delivery}), "delivery")
            self.assertEqual(wait.call_args.kwargs["return_when"], "FIRST_COMPLETED")


class TimedPlanning(Case):
    def setUp(self):
        super().setUp()
        self.runner = loop.JobRunner(self.team, loop.timed_notice, loop.machine_blocked)
        self.events = TimedEvents(self.team, eng.team, loop.CHECK_TTL)
        self.addCleanup(self.events.close)
        self.queue = EventQueue()
        self.mode("live")

    def mode(self, state):
        with eng.data() as db:
            loop.value(db, "mode", state)

    def add_timed(self, due, *, kind="schedule", status="active"):
        with eng.data() as db:
            repo = TimedRepo(db)
            item = repo.add(kind, "sample", "ada", due, {"message": "sample", "wake": "always",
                                                        "trigger": asdict(Trigger("now", ""))})
            if status != "active":
                repo.change(item, status)
            return item

    def probe(self, mono=10, wall=100):
        self.events.probe(self.queue, self.runner, mono, wall)
        return self.queue.deadlines.get("timed")

    def test_idle_uses_version_checks_and_external_earlier_deadlines_wake(self):
        with patch.object(timed_watch, "read_plan", wraps=timed_watch.read_plan) as read:
            self.assertIsNone(self.probe())
            for i in range(1, 6):
                self.assertIsNone(self.probe(10 + i, 100 + i))
            self.assertEqual(read.call_count, 1)
            self.add_timed(140)
            self.assertEqual(self.probe(20, 110), 50)
            earliest = self.add_timed(113, kind="monitor")
            self.assertEqual(self.probe(21, 111), 23)
            self.assertEqual(self.probe(22, 109), 26)  # a wall-clock step moves only the wall deadline
            self.assertEqual(read.call_count, 3)
            with eng.data() as db:
                TimedRepo(db).change(earliest, "cancelled")
            self.assertEqual(self.probe(23, 110), 53)

    def test_restart_rebuilds_overdue_work_and_observes_mode_switches(self):
        self.add_timed(90)
        self.mode("dry")
        self.assertIsNone(self.probe())
        self.mode("live")
        self.assertEqual(self.probe(), 10)
        self.events.close()
        self.events = TimedEvents(self.team, eng.team, loop.CHECK_TTL)
        self.addCleanup(self.events.close)
        self.assertEqual(self.probe(12, 102), 12)
        loop.run_timed(102, self.runner)
        self.assertIsNone(self.probe(12, 102))
        self.assertEqual(eng.status()["loop"]["mode"], "live")

    def test_waiting_jobs_wake_on_shared_machine_changes_and_hold_expiry(self):
        self.add_timed(90, kind="job", status="waiting")
        self.assertEqual(self.probe(), 10)
        self.events.last_attempt = 100
        self.assertIsNone(self.probe(11, 101))
        with eng.data() as db:
            loop.value(db, "machine_holds", {"bench": {"until": 115}})
        self.assertEqual(self.probe(12, 102), 12)
        self.events.last_attempt = 102
        self.assertEqual(self.probe(13, 103), 25)
        with eng.data() as db:
            db.execute("INSERT INTO use.machine_use (machine, team, project, task) VALUES (?, ?, ?, ?)",
                       ("bench", self.team, "sample", 1))
        self.assertEqual(self.probe(14, 104), 14)

    def test_an_overdue_waiting_job_does_not_keep_waking_the_queue(self):
        job = self.add_timed(90, kind="job")
        self.assertEqual(self.probe(), 10)
        for mono, wall in ((10, 100), (11, 101)):
            self.events.last_attempt = wall
            loop.run_timed(wall, self.runner)  # there is no shell gate
            with eng.data() as db:
                self.assertEqual(TimedRepo(db).get(job)["status"], "waiting")
            due = self.probe(mono + 1, wall + 1)
        self.assertIsNone(due)

    def test_running_jobs_wake_on_cancellation_and_adopted_exit(self):
        job = self.add_timed(90, kind="job")
        path = Path(self.team, "sample.log")
        with path.with_suffix(".lock").open("wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with eng.data() as db:
                repo = TimedRepo(db)
                repo.start(repo.get(job), 95, "sample-token", str(path))
            self.assertIsNone(self.probe())
            with eng.data() as db:
                TimedRepo(db).change(job, "cancelling")
            self.assertEqual(self.probe(), 10)
            loop.run_timed(100, self.runner)
            self.assertTrue(path.with_suffix(".cancel").exists())
            self.assertIsNone(self.probe())
            self.events.close()
            self.events = TimedEvents(self.team, eng.team, loop.CHECK_TTL)
            self.addCleanup(self.events.close)
            self.assertIsNone(self.probe())
            path.with_suffix(".exit").write_text(json.dumps(dict(rc=-1, result="cancelled")))
            self.assertEqual(self.probe(11, 101), 11)
        loop.run_timed(101, self.runner)
        with eng.data() as db:
            self.assertEqual(TimedRepo(db).get(job)["status"], "cancelled")
