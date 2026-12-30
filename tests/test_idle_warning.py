"""Large context warnings during log waits, once per running task, with their own threshold."""
import json
from pathlib import Path
import time
import unittest

from test_eng import Case, eng
from test_ctx import FakeLive
from domain.idle_cache import assess, request_deadline
import dash
import loop


class WarningLoop(FakeLive):
    def alerts(self):
        return [n for n in self.lead_notices() if "Large idle context" in n["text"]]

    def limits(self, **limits):
        cfg = eng.team()
        cfg["limits"].update(limits)
        eng.config("lead", json.dumps(cfg))

    def start(self, **fields):
        task = self.add(only=["ada"], **fields)
        self.gets("ada", task)
        return task

    def idle(self, used=60000):
        """A new idle episode whose cache is already over."""
        self.set("ada", ago=900, used=used, cache_ends=self.now - 1)

    def works(self):
        self.now += 60
        self.set("ada", "busy", wrote=self.now, used=60000)
        self.round()

    def wait(self, task, minutes=60):
        log = Path(self.dir, "log")
        log.touch()
        eng.until("ada", task, str(log), ["step done"], time.strftime("%H:%M", time.localtime(self.now + minutes * 60)))
        return log

    def badge(self):
        snap = dash.snapshot()
        row = next(r for r in dash.members_part(snap, self.now, 80)[4] if r.key == "ada")
        return "CACHE!" in "".join(text for text, _ in row) and snap["idle_cache"]["ada"]["message"] in eng.screen(snap)

    def test_three_waits_and_matches_of_one_task_never_warn(self):
        task = self.start()
        for n in range(1, 4):
            with self.subTest(wait=n):
                log = self.wait(task)
                self.idle()
                self.round()
                self.round(600)
                self.assertTrue(self.badge())
                with log.open("a") as f:
                    f.write("step done\n")
                self.round(15)
                self.assertEqual(self.typed_to(), [loop.line(loop.NEXT, "ada")] * n)
                self.round(15)      # ended, but not picked up yet
                self.assertIn("WAIT ENDED", eng.next_task("ada"))
                self.works()
                self.assertEqual(self.lead_notices(), [])
        self.assertEqual(self.task(task)["state"], "RUNNING")

    def test_one_warning_per_task_and_the_next_task_warns_again(self):
        task = self.start()
        for _ in range(3):
            self.idle()
            self.round()
            self.assertTrue(self.badge())
            self.works()
            self.assertEqual(len(self.alerts()), 1)
        self.wait(task)
        self.idle()
        self.round()
        self.assertEqual(len(self.alerts()), 1)
        self.works()
        self.done("ada", task)
        self.start()
        self.idle()
        self.round()
        self.assertEqual(len(self.alerts()), 2)
        self.assertEqual({n["mark"] for n in self.alerts()}, {"NOW"})

    def test_a_wait_uses_up_no_warning(self):
        task = self.start()
        log = self.wait(task)
        self.idle()
        self.round()
        log.write_text("step done\n")
        self.round(15)
        eng.next_task("ada")
        self.works()
        self.assertFalse(self.alerts())
        self.idle()
        self.round()
        self.assertEqual(len(self.alerts()), 1)

    def test_another_members_wait_hides_nothing(self):
        self.start()
        other = self.add(only=["ben"])
        self.gets("ben", other)
        eng.until("ben", other, str(Path(self.dir, "other")), ["x"], time.strftime("%H:%M", time.localtime(self.now + 3600)))
        self.idle()
        self.round()
        alert, = self.alerts()
        self.assertIn("ada", alert["text"])

    def test_side_task_alone_warns_once(self):
        self.start(side=True)
        for _ in range(2):
            self.idle()
            self.round()
            self.works()
        self.assertEqual(len(self.alerts()), 1)

    def test_warning_threshold_leaves_clearing_alone(self):
        group = eng.team()["members"]["ada"]["group"]
        self.limits(idle_warning={group: 200000})
        self.set("ada", ago=900, used=60000, cache_ends=self.now + 300)
        self.round()
        self.assertFalse(self.alerts())
        self.assertFalse(eng.status()["idle_cache"])
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])
        self.limits(idle_warning={group: 60000})
        self.round(1)
        self.assertEqual(len(self.alerts()), 1)


class WarningThreshold(Case):
    def test_default_override_and_protection(self):
        state = {"state": "idle", "since": 0, "used": 60000, "cache_ends": 900}
        for limits, warns, guarded in (
            ({}, True, True),
            ({"idle_context": {"g": 80000}}, False, False),
            ({"idle_warning": {"g": 60000}, "idle_context": {"g": 80000}}, True, False),
            ({"idle_warning": {"g": 60001}}, False, True),
            ({"idle_warning": {"other": 90000}}, True, True),
        ):
            cfg = {"members": {"m": {"group": "g"}}, "limits": limits}
            with self.subTest(limits=limits):
                self.assertEqual(bool(assess(cfg, "m", state, 1000)), warns)
                self.assertEqual(request_deadline(cfg, "m", state, "next", "remind 1 0"), 900 if guarded else None)

    def test_setting_must_be_a_positive_integer(self):
        cfg = eng.team()
        for bad in (0, -1, "50", True):
            cfg["limits"]["idle_warning"] = {"red": bad}
            self.no("limits.idle_warning.red", eng.config, "lead", json.dumps(cfg))
        cfg["limits"]["idle_warning"] = {"red": 1}
        eng.config("lead", json.dumps(cfg))


if __name__ == "__main__":
    unittest.main()
