"""--no-compact: one wait of one member. A later wait, task or run starts without it."""
import os
import time
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from engine import wait_preference
from store.state import value


class NoCompact(Case):
    def setUp(self):
        super().setUp()
        self.no_ = self.begin()

    def begin(self, who="ada", **more):
        no = self.add(only=[who], **more)
        eng.next_task(who, no)
        return no

    def skip(self, task="mine", who="ada"):
        with eng.data() as db:
            return wait_preference.skip(db, who, self.no_ if task == "mine" else task)

    def later(self, minutes=30):
        return time.strftime("%H:%M", time.localtime(time.time() + minutes * 60))

    def run_cli(self, *args):
        eng.main([*map(str, args), "--from", "ada"])

    def question(self, *more, line="which one?"):
        self.run_cli("report", self.no_, "QUESTION", line, *more)

    def until(self, *more):
        self.run_cli("until", self.no_, "--file", os.path.join(self.team, "run.log"), "--match", "END", "--by", self.later(), *more)

    def test_default_is_unchanged(self):
        self.until()
        self.assertFalse(self.skip())
        self.question()
        self.assertFalse(self.skip())
        with eng.data() as db:
            self.assertIsNone(value(db, wait_preference.STATE))

    def test_question_until_its_answer(self):
        self.question("--no-compact")
        self.assertTrue(self.skip())
        self.assertTrue(self.skip(None))
        self.assertFalse(self.skip(who="ben"))
        self.assertFalse(self.skip(None, "ben"))
        eng.report("ada", self.no_, "GREEN", "still here")
        self.assertTrue(self.skip())
        eng.answer("lead", self.no_, "the first")
        self.assertFalse(self.skip())
        self.question()                                     # the next wait of the same run
        self.assertFalse(self.skip())

    def test_the_latest_question_decides(self):
        self.question("--no-compact")
        self.question()
        self.assertFalse(self.skip())
        self.question("--no-compact")
        self.assertTrue(self.skip())

    def test_timed_wait_until_its_next_start(self):
        self.question("--no-compact", line="WAIT " + self.later())
        self.assertEqual(self.task(self.no_)["state"], "READY")
        self.assertTrue(self.skip())
        self.edit(self.no_, not_before="")
        eng.next_task("ada", self.no_)
        self.assertEqual(self.task(self.no_)["state"], "RUNNING")
        self.assertFalse(self.skip())

    def test_a_timed_wait_given_to_another_member(self):
        self.question("--no-compact", line="WAIT " + self.later())
        with eng.data() as db:
            eng.put(db, self.no_, member="ben")
        self.assertFalse(self.skip())
        self.assertFalse(self.skip(who="ben"))

    def test_red_waits_for_the_lead(self):
        self.run_cli("report", self.no_, "RED", "it fails", "--file", self.file, "--no-compact")
        self.assertTrue(self.skip())
        eng.answer("lead", self.no_, "go on")
        self.assertFalse(self.skip())

    def test_log_wait_until_it_ends_or_is_replaced(self):
        self.until("--no-compact")
        self.assertTrue(self.skip())
        eng.report("ada", self.no_, "RED", "one part", self.file, keep=True)        # the log wait goes on
        self.assertTrue(self.skip())
        with eng.data() as db:
            waits = value(db, "untils")
            value(db, "untils", {k: {**w, "ended": "match"} for k, w in waits.items()})
        self.assertFalse(self.skip())

    def wait_id(self):
        with eng.data() as db:
            return value(db, "untils")[str(self.no_)]["id"]

    def test_a_replaced_log_wait_is_new_even_when_the_clock_stands_or_goes_back(self):
        now, ids = time.time(), []
        for back, choice in ((0, ["--no-compact"]), (0, []), (0, ["--no-compact"]), (60, []), (60, ["--no-compact"])):
            with patch("time.time", return_value=now - back):
                self.until(*choice)
                self.assertEqual(self.skip(), bool(choice))
                ids.append(self.wait_id())
        self.assertEqual(ids, list(range(int(now * 1000), int(now * 1000) + 5)))

    def test_a_removed_log_wait_does_not_give_its_id_to_the_next(self):
        with patch("time.time", return_value=time.time()):
            self.until("--no-compact")
            first = self.wait_id()
            with eng.data() as db:
                value(db, "untils", {})                     # as after it ended and was shown
            self.until()
            self.assertGreater(self.wait_id(), first)
            self.assertFalse(self.skip())

    def test_a_wait_stored_before_the_last_id_was_kept_is_not_reused(self):
        now = time.time()
        with patch("time.time", return_value=now):
            self.until("--no-compact")
            with eng.data() as db:
                value(db, "until_last_id", 0)
            self.until()
            self.assertFalse(self.skip())

    def test_another_task_or_member_does_not_inherit_it(self):
        self.question("--no-compact")
        other = self.begin()
        self.assertFalse(self.skip(other))
        self.assertTrue(self.skip())                        # the question itself is still open
        self.edit(self.no_, state="READY")                  # the lead ends the wait without an answer
        self.assertFalse(self.skip())
        self.assertFalse(self.skip(None))

    def test_a_restarted_task_does_not_inherit_it(self):
        self.until("--no-compact")
        with eng.data() as db:
            eng.note(db, "ada", self.no_, "started")
        self.assertFalse(self.skip())

    def test_a_handoff_ends_it(self):
        self.until("--no-compact")
        eng.later("ada", self.no_, "now", self.file)
        self.assertFalse(self.skip())

    def test_a_hold(self):
        self.until("--no-compact")
        self.edit(self.no_, hold="stop here")               # the lead ends the log wait
        self.assertNotEqual(self.task(self.no_)["state"], "RUNNING")
        self.assertFalse(self.skip())
        self.edit(self.no_, state="READY")
        eng.next_task("ada", self.no_)
        self.question("--no-compact")
        self.edit(self.no_, hold="not yet")                 # the question stays open
        self.assertTrue(self.skip())

    def test_old_choices_are_dropped(self):
        self.question("--no-compact")
        first = self.no_
        eng.answer("lead", first, "yes")
        eng.report("ada", first, "DONE", "it is so", self.file)
        self.no_ = self.begin()
        self.question("--no-compact")
        with eng.data() as db:
            self.assertEqual(list(value(db, wait_preference.STATE)), [str(self.no_)])

    def test_refused_without_a_wait_and_nothing_is_stored(self):
        def reports():
            with eng.data() as db:
                return db.execute("SELECT count(*) FROM report").fetchone()[0]
        for state, keep in (("GREEN", False), ("DONE", False), ("GO", False), ("NOGO", False), ("RED", True)):
            self.no("only for a wait", eng.report, "ada", self.no_, state, "a line", self.file, keep, no_compact=True)
        self.assertEqual(reports(), 0)
        eng.report("ada", self.no_, "DONE", "it is so", self.file)
        self.no("does not wait now", eng.report, "ada", self.no_, "QUESTION", "more?", no_compact=True)
        look = self.begin(kind="look")
        self.no("does not wait now", eng.report, "ada", look, "RED", "a line", self.file, no_compact=True)
        self.assertEqual((reports(), self.task(look)["state"]), (1, "RUNNING"))


if __name__ == "__main__":
    unittest.main()
