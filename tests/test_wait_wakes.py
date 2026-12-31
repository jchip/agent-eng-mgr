"""An unread answer goes before the older compact near the end of the cache. Everything else about that compact stays."""
import json
import unittest

from test_ctx import MIN, FakeLive
from test_eng import eng
import loop


class AnswerFirst(FakeLive):
    def setUp(self):
        super().setUp()
        self.task_id = self.add(only=["ada"])
        self.gets("ada", self.task_id)
        self.next_line = loop.line(loop.NEXT, "ada")

    def idle(self, **more):
        self.set("ada", **{"used": 207_000, "cache_ends": self.now + 9 * MIN, "user_prompt": True, **more})

    def answered(self):
        eng.report("ada", self.task_id, "QUESTION", "which format?")
        eng.answer("lead", self.task_id, "the new one")

    def test_the_answer_is_typed_and_no_compact_or_save_before_it(self):
        cfg = eng.team()
        cfg["members"]["ada"]["context"] = 150_000          # over its limit: a save would be the next choice
        eng.config("lead", json.dumps(cfg))
        self.answered()
        self.idle()
        self.round()
        self.assertEqual(self.typed_to(), [])
        self.round(loop.REMIND)
        self.assertEqual(self.typed_to(), [self.next_line])
        self.round(15)
        self.assertEqual(self.typed_to(), [self.next_line])

    def test_an_answer_to_a_red_that_goes_on_counts_too(self):
        eng.report("ada", self.task_id, "RED", "one part fails", self.file, keep=True)
        eng.answer("lead", self.task_id, "skip that part")
        self.idle()
        self.round()
        self.assertEqual(self.typed_to(), [self.next_line])

    def test_the_compact_comes_once_the_answer_is_read(self):
        self.answered()
        self.assertIn("the new one", eng.next_task("ada"))
        self.idle()
        self.round()
        self.assertEqual(self.typed_to(), ["/compact"])

    def test_a_task_without_an_answer_is_compacted_as_before(self):
        self.idle(state="shell")
        self.round()
        self.assertEqual(self.typed_to(), ["/compact"])


if __name__ == "__main__":
    unittest.main()
