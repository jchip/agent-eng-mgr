"""Public task selection entry points and live loop callbacks."""
import inspect
from unittest.mock import patch

from test_eng import Case, eng
import loop


class Selection(Case):
    def test_cli_delegates_task_selection(self):
        for hook in (eng.blocked, eng.misfit, eng.preferred_free, eng.pick, eng.member_free):
            if hook.__module__ == "eng":
                self.assertLessEqual(len(inspect.getsourcelines(hook)[0]), 4, hook.__name__)

    def test_pick_rechecks_resource_and_preference_hooks(self):
        no = self.add(machines=["bench"])
        cfg = eng.team()
        with eng.data() as db:
            with patch("loop.busy_resources", return_value={"bench": {"why": "in use"}}):
                task, reasons = eng.pick(db, cfg, "ada")
                self.assertIsNone(task)
                self.assertIn("in use", reasons[0])
            with patch("eng.preferred_free", return_value="reserved"):
                self.assertEqual(eng.pick(db, cfg, "ada"), (None, [f"  {no}: reserved"]))
            self.assertEqual(eng.pick(db, cfg, "ada")[0]["id"], no)

    def test_busy_return_reads_the_clock_and_current_loop_state(self):
        values = {"beat": 1000, "states": {"ada": {"state": "busy", "since": 100}}}
        with eng.data() as db, patch.object(loop, "value", side_effect=lambda db, key: values.get(key)):
            with patch("time.time", return_value=1000):
                self.assertTrue(eng.observed_busy(db, "ada", seconds=900))
                self.assertFalse(eng.observed_busy(db, "ada", seconds=901))
            with patch("time.time", return_value=1001 + loop.DEAD):
                self.assertFalse(eng.observed_busy(db, "ada"))

    def test_reservation_before_and_after_due_with_busy_or_free_holder(self):
        no = self.add()
        cfg = eng.team()
        with eng.data() as db:
            loop.value(db, "reservations", {str(no): dict(member="ada", not_before=100)})
            for now, state, available in ((99, "busy", False), (100, "idle", False), (100, "busy", True)):
                with self.subTest(now=now, state=state), patch("time.time", return_value=now):
                    loop.value(db, "states", {"ada": dict(state=state)})
                    task, reasons = eng.pick(db, cfg, "ben")
                    self.assertEqual(task is not None, available)
                    self.assertEqual(reasons, [] if available else [f"  {no}: reserved for ada"])

    def test_explicit_override_keeps_never_and_prior_review_rules(self):
        no = self.add(only=["ada"], never=["ben"], needs_look=True)
        self.gets("ada", no)
        self.done("ada", no)
        self.gets("ben", no + 1)
        with eng.data() as db:
            cfg, work, look = eng.team(), eng.get(db, no), eng.get(db, no + 1)
            self.assertIsNone(eng.not_for(db, cfg, work, "dora", ignore_only=True))
            self.assertEqual(eng.not_for(db, cfg, work, "ben", ignore_only=True), "it is for somebody else")
            self.assertEqual(eng.misfit(db, cfg, work, "ben", ignore_only=True), "you looked at it")
            self.assertEqual(eng.misfit(db, cfg, look, "ada", ignore_only=True), "it looks at your own work")
