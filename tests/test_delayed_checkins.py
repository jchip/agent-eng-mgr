"""Delayed lead check-ins use current availability and preserve independent events."""
import contextlib
import io
import json
import os
from unittest.mock import patch

from test_lead_batching import near_midnight
from test_loop import Loop, eng
import lead_wake
import loop


class DelayedCheckins(Loop):
    def setUp(self):
        super().setUp()
        for stub in (patch.dict(os.environ, HOME=self.dir), patch("window.seats", return_value=lambda pid: (None, 0)),
                     patch("loop.of_jams", return_value=[])):
            stub.start()
            self.addCleanup(stub.stop)

    def batch(self, extra=None):
        self.set("ada", ago=600)
        self.set("ben", ago=600)
        eng.idle_ok("lead", "ben", eng.hm(self.now + 1200).split()[-1], "reserved")
        if extra:
            with eng.data() as db:
                loop.collect_batch(db, [extra], self.now)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertIn("ada free", got[0][3])
        self.assertIn("ben idle-ok", got[0][3])
        return got[0][3]

    def notices(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            eng.main(["notices", "--from", "lead", "--json"])
        return json.loads(out.getvalue())

    def test_task_started_and_idle_ok_ended(self):
        self.batch()
        self.gets("ada", self.add(only=["ada"]))
        eng.idle_ok("lead", "ben", off=True)
        current, = self.notices()
        self.assertNotIn("ada free", current["text"])
        self.assertNotIn("idle-ok", current["text"])
        self.assertIn("ben free", current["text"])
        self.assertEqual(self.notices(), [])
        self.set("ada", "busy", wrote=self.now)
        self.assertEqual(self.round(loop.LEAD_QUIET + 1), [])

    def test_empty_give_work_cannot_wake_or_reappear(self):
        self.batch()
        self.gets("ada", self.add(only=["ada"]))
        with eng.data() as db:
            self.assertEqual(lead_wake.LeadWake.waiting_notices(db, self.now), (0, None))
        self.assertEqual(self.notices(), [])
        eng.idle_ok("lead", "ben", off=True)
        self.assertEqual(self.notices(), [])

    def test_preserves_unrelated_alert_and_report_like_text(self):
        text = "give work: ada free and ben idle-ok"
        self.batch(loop.notice("NOW", "event", None, None, text, "lead"))
        self.gets("ada", self.add(only=["ada"]))
        eng.idle_ok("lead", "ben", off=True)
        with eng.data() as db:
            loop.keep(db, [loop.notice("NOW", "another", None, None, "other event", "lead")], self.now)
        checkin, other = self.notices()
        self.assertIn("decide: " + text, checkin["text"])
        self.assertEqual(checkin["text"].count("ada free"), 1)
        self.assertNotIn("reserved", checkin["text"])
        self.assertEqual(other["text"], "other event")

    def test_resolved_task_removed_for_wait_too(self):
        task = self.add("decision", priority=1, level="low", only=["cleo"])
        self.now += loop.LEAD_QUIET + 1
        self.set("cleo", "busy", wrote=self.now)
        self.assertIn("decision", self.batch())
        self.edit(task, state="DROPPED")
        checkin, = loop.wait("lead", hours=0)
        self.assertIn("ada free", checkin["text"])
        self.assertNotIn("decision", checkin["text"])

    def test_resolved_task_removed_across_midnight(self):
        with near_midnight(self):
            self.test_resolved_task_removed_for_wait_too()

    def test_new_checkin_replaces_only_earlier_availability(self):
        self.batch(loop.notice("NOW", "event", None, None, "first item", "lead"))
        with eng.data() as db:
            loop.collect_batch(db, [loop.notice("NOW", "next event", None, None, "second item", "lead")], self.now)
        self.round(15)
        first, second = self.notices()
        self.assertIn("first item", first["text"])
        self.assertIn("second item", second["text"])
        self.assertNotIn("give work", first["text"])
        self.assertIn("give work", second["text"])

    def test_expiration_and_renaming_use_member_ids(self):
        self.batch()
        self.gets("ada", self.add(only=["ada"]))
        cfg = eng.team()
        cfg["members"]["ben"]["name"] = "worker"
        eng.write(cfg)
        with eng.data() as db:
            marks = loop.value(db, "idle_ok")
            marks["ben"]["until"] = self.now
            loop.value(db, "idle_ok", marks)
        current, = self.notices()
        self.assertIn("worker free", current["text"])
        self.assertNotIn("ben", current["text"])
        with eng.data() as db:
            self.assertNotIn("ben", loop.value(db, "idle_ok_expired"))
