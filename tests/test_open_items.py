"""Reading a lead notice and resolving the underlying report are separate actions."""
import time

from test_ctx import FakeLive
from test_eng import eng
import dash
import loop
from lead_wake import LeadWake
from engine.lead_items import open_items, record_reads


class OpenItems(FakeLive):
    def setUp(self):
        super().setUp()
        self.job = self.add(only=["ada"], machines=["bench"], minutes=30)
        self.gets("ada", self.job)
        self.set("ada", "busy", wrote=self.now)

    def red(self):
        eng.report("ada", self.job, "RED", "check failed", self.file, keep=True)

    def row(self):
        snapshot = dash.snapshot()
        self.assertEqual([t["id"] for t in snapshot["lead"]], [self.job])
        return snapshot["lead"][0], dash.plain(dash.lead_part(snapshot, self.now)[4])

    def test_busy_answer_closes_only_this_report_and_identical_red_reopens(self):
        self.red()
        before = self.task(self.job)
        self.round()
        notices = LeadWake.read_notices("lead")
        self.assertIn("check failed", notices[0]["text"])
        self.assertIn("unread", self.row()[1])
        self.now += 60
        LeadWake.mark_read(notices)
        row, text = self.row()
        self.assertEqual((row["read_at"], row["read_count"]), (self.now, 1))
        self.assertIn(time.strftime("read %H:%M", time.localtime(self.now)), text)
        self.assertIn("1x", text)

        eng.answer("lead", self.job, "retry once", self.file)
        self.assertEqual(dash.snapshot()["lead"], [])
        self.assertEqual(self.task(self.job), before)
        self.assertEqual(self.used(), {"bench": self.job})
        with eng.data() as db:
            decisions = loop.judge(db, eng.team(), loop.value(db, "states"), self.now)
            self.assertFalse(any(n["types"] for n in decisions), decisions)
        self.assertEqual(self.round(), [])
        self.assertEqual(self.typed_to(), [])
        self.assertIn("retry once", eng.show(self.job))
        self.assertIn(f"retry once ({self.file})", eng.next_task("ada"))
        self.assertNotIn("retry once", eng.next_task("ada"))
        self.red()
        self.assertIn("check failed", str(self.round()))
        row, text = self.row()
        self.assertEqual((row["read_at"], row["read_count"]), (None, 0))
        self.assertIn("unread", text)
        self.done("ada", self.job)
        self.assertEqual(dash.snapshot()["lead"], [])

    def test_old_direct_notice_cannot_mark_replacement_read(self):
        self.red()
        old = LeadWake.read_notices("lead")
        eng.answer("lead", self.job, "retry")
        self.red()
        LeadWake.mark_read(old)
        new = LeadWake.read_notices("lead")
        self.assertEqual(len(new), 1)
        self.assertIn("unread", self.row()[1])
        LeadWake.mark_read(new)
        self.assertEqual(self.row()[0]["read_count"], 1)

    def test_wait_records_only_the_reports_visible_in_the_batch(self):
        question = self.add(only=["ben"])
        self.gets("ben", question)
        eng.report("ben", question, "QUESTION", "which input?")
        self.red()
        self.round()
        batch = loop.wait("lead")
        self.assertIn("which input?", batch[0]["text"])
        self.assertIn("check failed", batch[0]["text"])
        loop.told(batch)
        rows = dash.snapshot()["lead"]
        self.assertEqual({t["id"]: t["read_count"] for t in rows}, {question: 1, self.job: 1})

    def test_truncated_report_is_unread(self):
        with eng.data() as db:
            notices = [loop.notice("NOW", f"event {i}", None, None, "event", "lead")
                       for i in range(loop.CHECKIN_LINES)]
            loop.collect_batch(db, notices, self.now)
        self.red()
        self.round()
        batch = LeadWake.read_notices("lead")
        self.assertNotIn("check failed", batch[0]["text"])
        LeadWake.mark_read(batch)
        self.assertIn("unread", self.row()[1])

    def test_refresh_counts_the_report_that_became_visible(self):
        eng.out("lead", "ben", "away")
        with eng.data() as db:
            events = [loop.notice("NOW", f"event {i}", None, None, "event", "lead")
                      for i in range(loop.CHECKIN_LINES - 2)]
            loop.collect_batch(db, events, self.now)
        self.red()
        self.assertNotIn("check failed", str(self.round()))
        eng.out("lead", "ben", "")
        batch = LeadWake.read_notices("lead")
        self.assertIn("check failed", batch[0]["text"])
        LeadWake.mark_read(batch)
        self.assertEqual(self.row()[0]["read_at"], self.now)

    def test_plain_red_read_count_tracks_displays_and_ignores_empty_wait(self):
        eng.report("ada", self.job, "RED", "stopped", self.file)
        loop.told(loop.wait("lead"))
        self.assertEqual(self.row()[0]["read_count"], 1)
        self.now += 60
        loop.told([{"text": "nothing waiting"}])
        self.assertEqual(self.row()[0]["read_count"], 1)
        with eng.data() as db:
            item = dict(key=open_items(db)[0]["report_key"])
            record_reads(db, [item, item], self.now)
        row, text = self.row()
        self.assertEqual((row["read_at"], row["read_count"]), (self.now, 2))
        self.assertIn("2x", text)
