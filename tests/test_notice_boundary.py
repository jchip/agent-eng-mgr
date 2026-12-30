"""Idle and check-in behavior through the loop entry points."""
import json
import time
from unittest.mock import patch

from test_eng import Case, eng
import loop


class NoticeBoundary(Case):
    def test_notice_logic_lives_in_the_engine(self):
        for name in ("ps_secs", "of_jams", "idle_ok_state", "member_status", "actionable_tasks", "no_fit",
                     "collect_batch", "decide_notify", "format_checkin", "checkin"):
            with self.subTest(name=name):
                self.assertTrue(getattr(loop, name).__module__.startswith("engine."))

    def test_lead_suggestions_keep_seniority_when_relaxing_assignment(self):
        cfg = eng.team()
        for who, seniority in (("ada", "staff"), ("ben", "junior"), ("cleo", "senior")):
            cfg["members"][who]["seniority"] = seniority
        eng.config("lead", json.dumps(cfg))
        waiting = self.add(only=["ada"], seniority="staff")
        self.gets("ada", waiting)
        eng.report("ada", waiting, "QUESTION", "which option?")
        restricted = self.add(only=["ada"], seniority="senior")
        level_only = self.add(level="high", seniority="senior")
        with eng.data() as db:
            found = {task["id"]: fit for task, fit, _ in loop.actionable_tasks(db, cfg, ["ben", "cleo"])}
            reason = [f"{restricted}: it is for somebody else"]
            self.assertNotIn("--only task", loop.no_fit(db, cfg, reason, "ben"))
            self.assertIn("waits for ada", loop.no_fit(db, cfg, reason, "cleo"))
        self.assertEqual(found, {restricted: ["cleo"], level_only: ["cleo"]})

    def test_idle_task_status_uses_the_later_of_start_and_pane_idle(self):
        task = self.add()
        now = time.time()
        with patch("time.time", return_value=now):
            self.gets("ada", task)
        with eng.data() as db:
            cfg = eng.team()
            for since, effective in ((now - 600, now), (now + 30, now + 30)):
                with self.subTest(since=since):
                    state = {"state": "idle", "since": since}
                    working, at = loop.member_status(db, cfg, "ada", state, effective + loop.REMIND - 1)
                    waiting, later_at = loop.member_status(db, cfg, "ada", state, effective + loop.REMIND)
                    self.assertTrue(working.startswith("works on task"))
                    self.assertTrue(waiting.startswith("waits, idle with task"))
                    self.assertEqual((at, later_at), (effective, effective))

    def test_urgent_batch_renders_once_via_the_loop_hook(self):
        now = time.time()
        notice = loop.notice("NOW", "sample notice", None, None, "sample decision", "lead")
        with eng.data() as db, patch("loop.log") as log, patch("loop.format_checkin", wraps=loop.format_checkin) as render:
            cfg = eng.team()
            self.assertEqual(loop.collect_batch(db, [notice, notice], now), [])
            self.assertEqual(len(loop.value(db, "batch")), 1)
            checkin, _ = loop.checkin(db, cfg, {}, now)
            self.assertIn("sample decision", checkin["text"])
            self.assertEqual(loop.collect_batch(db, [notice], now + 15), [])
            self.assertIsNone(loop.checkin(db, cfg, {}, now + 15)[0])
            self.assertEqual(log.call_count, 2)
            render.assert_called_once()

    def test_machine_hold_expiration_is_reported_once(self):
        now = time.time()
        told = []
        with eng.data() as db:
            cfg = eng.team()
            loop.value(db, "machine_holds", {"bench": {"by": "lead", "since": now - 120, "until": now - 60, "why": "setup"}})
            for at in (now, now + 15):
                loop.of_machine_holds(db, cfg, at, lambda *args: told.append(args))
            self.assertFalse(loop.value(db, "machine_holds_expired"))
        self.assertEqual(len(told), 1)
        self.assertIn("hold on bench ended", told[0][-1])
