"""Open decisions ride along on notices and only wake a quiet lead at intervals."""
from contextlib import redirect_stdout
import io
import json
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
from test_lead_batching import near_midnight
import dash
import loop
from lead_wake import LeadWake


class StillOpen(FakeLive):
    def setUp(self):
        super().setUp()
        self.job = self.add(only=["ada"])
        self.gets("ada", self.job)
        self.red()

    def red(self):
        eng.report("ada", self.job, "RED", "check failed", self.file, keep=True)

    def notices(self, *options):
        out = io.StringIO()
        with redirect_stdout(out):
            eng.main(["notices", "--from", "lead", *options])
        return out.getvalue()

    def test_three_reads_grow_then_answer_closes(self):
        self.round()
        for count in range(1, 4):
            self.now += 60
            text = self.notices()
            self.assertTrue(text.startswith("STILL OPEN\n"), text)
            row = text.splitlines()[1]
            self.assertIn(f"ada task {self.job}", row)
            self.assertIn("check failed", row)
            self.assertIn(f"{count}m", row)
            self.assertIn(f'{eng.command("answer", "lead")} {self.job} "<answer>"', row)
            item, = dash.snapshot()["lead"]
            self.assertEqual((item["read_at"], item["read_count"]), (self.now, count))
        self.assertIn("nothing follows", eng.answer("lead", self.job, "retry"))
        self.assertEqual(self.notices().strip(), "nothing waiting")
        self.assertEqual(json.loads(self.notices("--json")), [])

    def test_every_board_item_precedes_unread_even_over_the_limit(self):
        for i in range(11):
            job = self.add(only=["ben"])
            self.gets("ben", job)
            eng.report("ben", job, "QUESTION", f"option {i}?")
        board = dash.snapshot()["lead"]
        self.assertEqual(len(board), 12)
        rows = json.loads(self.notices("--json"))
        self.assertEqual([r["task"] for r in rows if r["mark"] == "STILL OPEN"], [t["id"] for t in board])
        with eng.data() as db:
            loop.keep(db, [loop.notice("NOW", "event", None, None, "new event", "lead")], self.now)
        text = self.notices()
        self.assertIn("new event", text)
        for i, t in enumerate(board, 1):
            self.assertIn(f"task {t['id']}:", text.splitlines()[i])
            self.assertIn(t["note"], text.splitlines()[i])
        self.assertEqual({t["read_count"] for t in dash.snapshot()["lead"]}, {2})

    def test_edit_hold_drop_and_new_report_close_the_previous_decision(self):
        self.notices()
        follow = self.add(continues=self.job, only=["ben"])
        self.assertIn(f"follow-up task {follow}", self.edit(self.job, priority=1))
        self.assertNotIn("STILL OPEN", self.notices())
        self.red()
        self.assertIn("STILL OPEN", self.notices())
        eng.report("ada", self.job, "GREEN", "fixed")
        self.assertNotIn("STILL OPEN", self.notices())
        self.red()
        self.assertIn(f"follow-up task {follow}", self.edit(self.job, hold="pause"))
        self.assertNotIn("STILL OPEN", self.notices())
        self.gets("ben", follow)
        eng.report("ben", follow, "RED", "halt", self.file)
        self.assertIn("STILL OPEN", self.notices())
        self.assertIn("nothing follows", self.edit(follow, state="DROPPED"))
        self.assertNotIn("STILL OPEN", self.notices())

    def test_early_read_survives_later_grouping(self):
        with eng.data() as db:
            loop.value(db, "beat", self.now)
        self.assertIn("STILL OPEN", self.notices())
        self.round(5)
        self.assertEqual(dash.snapshot()["lead"][0]["read_count"], 1)
        self.assertIn("STILL OPEN", self.notices())
        self.assertEqual(dash.snapshot()["lead"][0]["read_count"], 2)

    def test_unassigned_wait_supplies_edit_command(self):
        eng.answer("lead", self.job, "continue")
        job = self.add(state="WAITS")
        self.assertIn(f'{eng.command("edit", "lead")} {job} --state READY', self.notices())
        self.assertIn("nothing follows", self.edit(job, state="READY"))
        self.assertEqual(dash.snapshot()["lead"], [])

    def test_watch_and_dependent_identified_on_answer(self):
        eng.until("ada", self.job, self.file, ["done"], eng.hm(self.now + 1200).split()[-1])
        follow = self.add(after=[self.job])
        text = eng.answer("lead", self.job, "continue")
        self.assertIn(f"watch {self.file}", text)
        self.assertIn(f"follow-up task {follow}", text)

    def test_watch_ends_after_midnight(self):
        with near_midnight(self):
            self.test_watch_and_dependent_identified_on_answer()

    def wake(self, later):
        self.now += later
        state = dict(state="idle", session="lead-session", name="lead")
        with patch("loop.claude", return_value=state):
            return LeadWake().step(eng.team(), None, self.now)

    def test_quiet_wakes_use_fixed_command_once_per_interval(self):
        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%99"}
        eng.config("lead", json.dumps(cfg))
        self.notices()
        self.assertFalse(self.wake(1799))
        self.assertTrue(self.wake(1))
        self.assertFalse(self.wake(300))
        self.assertFalse(self.wake(1499))
        self.assertTrue(self.wake(1))
        self.assertEqual(self.typed, [("%99", f"Run: {eng.command('notices', 'lead')}")] * 2)
        self.assertEqual(dash.snapshot()["lead"][0]["read_count"], 1)
        eng.answer("lead", self.job, "continue")
        self.assertFalse(self.wake(1800))

    def test_configured_interval_resets_on_ordinary_read(self):
        cfg = eng.team()
        cfg.setdefault("limits", {})["open_again_minutes"] = 0
        self.no("must be 1 or more", eng.config, "lead", json.dumps(cfg))
        cfg["limits"]["open_again_minutes"] = 4
        eng.config("lead", json.dumps(cfg))
        self.notices()
        self.now += 180
        with eng.data() as db:
            loop.keep(db, [loop.notice("NOW", "event", None, None, "event", "lead")], self.now)
            self.assertEqual(LeadWake.waiting_notices(db, self.now)[0], 1)
        self.assertIn("STILL OPEN", self.notices())
        with eng.data() as db:
            self.assertEqual(LeadWake.waiting_notices(db, self.now + 239)[0], 0)
            self.assertEqual(LeadWake.waiting_notices(db, self.now + 240)[0], 1)
