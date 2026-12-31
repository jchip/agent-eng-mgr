"""Only a member that really waits is compacted. Idle with a running task is ordinary work and keeps its old rules."""
import json
import unittest

import test_wait_compact_flow as flow
from test_eng import eng
from engine import wait_compact
from store.state import value
import loop

MIN, CLAUDE = flow.MIN, flow.CLAUDE


class Narrow(flow.Waits):
    def protected(self, who="ada"):
        with eng.data() as db:
            cfg = eng.team()
            return wait_compact.protected(db, cfg, who, self.states[cfg["members"][who]["pane"]], self.now)

    def allow_idle(self, minutes, who="ada"):
        self.cli("idle-ok", who, "--until", self.at(minutes * MIN), "a build runs", "--from", "lead")

    def seen_waiting(self):
        task = self.working()
        self.idle(state="waiting")
        self.round()
        return task

    def test_idle_with_a_running_task_is_ordinary_work(self):
        self.working()
        self.idle()
        self.round(CLAUDE)
        self.round(MIN)
        self.assertFalse(self.protected())
        self.assertEqual(self.compacts(), 0)
        with eng.data() as db:
            self.assertNotIn("ada", value(db, wait_compact.STATE) or {})

    def test_a_managed_member_still_saves_ordinary_work(self):
        cfg = eng.team()
        cfg["members"]["ada"]["manage_context"] = True
        eng.config("lead", json.dumps(cfg))
        self.working()
        self.idle()
        self.round(5 * MIN)
        self.assertEqual(self.typed_to(), [loop.line(loop.SAVE, "ada")])

    def test_red_waits_for_the_lead_until_the_answer(self):
        task = self.working()
        self.cli("report", task, "RED", "it fails", "--file", self.file, "--from", "ada")
        self.idle()
        self.cross(CLAUDE)
        self.cli("answer", task, "go on", "--from", "lead")
        self.assertFalse(self.protected())

    def test_idle_ok_counts_only_with_a_task_and_until_its_end(self):
        self.idle("ben")
        self.allow_idle(40, "ben")
        self.working()
        self.idle()
        self.allow_idle(40)
        self.round(30 * MIN)
        self.assertTrue(self.protected())
        self.allow_idle(40)                                 # an extension continues the same wait
        self.allow_idle(40, "ben")
        self.cross(CLAUDE - 30 * MIN)
        self.assertEqual(self.compacts("ben"), 0)
        self.assertFalse(self.protected("ben"))
        self.round(MIN)
        self.assertEqual(self.compacts(), 1)
        self.now += 26 * MIN
        self.assertFalse(self.protected())

    def test_a_dialog_gets_nothing_and_the_safe_idle_after_it_is_a_wait(self):
        self.seen_waiting()
        self.assertTrue(self.protected())
        self.round(CLAUDE)
        self.idle(draft=True)
        self.round(1)
        self.assertEqual(self.typed_to(), [])
        self.idle()
        self.round(1)
        self.assertEqual(self.compacts(), 1)
        self.idle(state="busy")                             # the compact runs
        self.round(30)
        self.idle(used=20000)
        self.round(30)
        self.assertTrue(self.protected())
        self.round(CLAUDE)
        self.assertEqual(self.compacts(), 1)

    def test_an_observed_wait_ends_when_the_work_goes_on(self):
        for how in ("busy", "asked", "session", "task", "new-idle"):
            with self.subTest(how):
                self.team = self.new_team("case-" + how)
                with eng.data() as db:
                    loop.value(db, "tmux", self.fake_server)
                    loop.value(db, "mode", "live")
                self.typed.clear()
                task = self.seen_waiting()
                self.idle()
                self.round(MIN)
                self.assertTrue(self.protected())
                more = {}
                if how == "busy":
                    self.idle(state="busy")
                    self.round(15)
                elif how == "task":
                    self.done("ada", task)
                    self.working()
                elif how == "asked":
                    more = {"asked": self.now}
                elif how == "session":
                    more = {"session": "another"}
                self.idle(**more)
                self.assertFalse(how != "busy" and self.protected())
                self.round(15)
                self.assertFalse(self.protected())
                self.round(CLAUDE)
                self.assertEqual(self.compacts(), 0)

    def test_idle_declared_waits_use_the_new_threshold_near_cache_expiry(self):
        self.question("ada")
        self.until_log("ben")
        task = self.working("cleo")
        self.cli("report", task, "RED", "it fails", "--file", self.file, "--from", "cleo")
        end = self.now + 9 * MIN
        for who in ("ada", "ben", "cleo"):
            self.idle(who, used=207_000, cache_ends=end)
        self.round()
        self.assertEqual(self.typed, [])
        self.round(9 * MIN * 3 // 4 - 1)
        self.assertEqual(self.typed, [])
        self.round(1)
        for who in ("ada", "ben", "cleo"):
            self.assertEqual(self.typed_to(who), ["/compact"])

    def test_the_older_compact_does_not_follow_a_wait_compact(self):
        self.until_log()
        self.idle(used=207_000, cache_ends=self.now + 60 * MIN)
        self.cross(CLAUDE)
        self.idle(state="shell", used=207_000, cache_ends=self.now + 6 * MIN)
        self.round(1)
        self.assertEqual(self.compacts(), 1)

    def test_a_log_wait_in_a_shell_keeps_the_older_compact_unless_opted_out(self):
        end = self.now + 9 * MIN
        for who, flags, count in (("ada", (), 1), ("ben", ("--no-compact",), 0)):
            with self.subTest(who):
                self.until_log(who, *flags)
                self.idle(who, state="shell", used=207_000, cache_ends=end)
                self.round()
                self.assertEqual(self.compacts(who), count)
        self.round(1)
        for who in ("ada", "ben"):
            self.idle(who, used=207_000, cache_ends=end)
        self.round(9 * MIN * 3 // 4 - 1)
        self.assertEqual((self.compacts("ada"), self.compacts("ben")), (1, 0))


    def test_a_shell_with_side_work_keeps_the_main_wait_opt_out(self):
        self.until_log("ada", "--no-compact")
        side = self.add(only=["ada"], side=True)
        self.assertIn(f"Task {side} ", eng.next_task("ada", side))
        self.idle(state="shell", used=207_000, cache_ends=self.now + 9 * MIN)
        self.round()
        self.assertTrue(self.protected())
        self.assertEqual(self.compacts(), 0)
if __name__ == "__main__":

    unittest.main()
