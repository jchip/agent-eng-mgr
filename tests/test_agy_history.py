"""Exercise agy history through the existing capture and adapter entry points."""
import unittest

from test_agy import screen
from agents import adapters, agy
from agents.agy_hint import AUTO_PROMPT


class AgyHistory(unittest.TestCase):
    def test_visible_history_uses_only_the_active_prompt_and_its_upper_rule(self):
        self.assertIs(adapters._agy_nonempty, agy._agy_nonempty)
        self.assertEqual(agy._agy_nonempty.__module__, agy.__name__)
        self.assertFalse(agy._agy_nonempty(screen()[0], 100))
        self.assertTrue(agy._agy_nonempty(screen(prompt=AUTO_PROMPT, before=("Earlier message",))[0], 100))

    def test_activity_reads_only_anchored_messages_and_an_unscrolled_start(self):
        history = ["", "New conversation", "─" * 60, "> Example message", "> unanchored"]
        text, y = screen(before=history)
        for scrolled, expected in (("0", 2), ("1", None)):
            with self.subTest(scrolled=scrolled):
                def tmux(cfg, verb, *args):
                    return f"{y} 2 0 0 agy\t{scrolled}\n" if verb == "display-message" else text

                def activity(read, cfg, pane, capture, rows, start, message, work):
                    self.assertEqual(rows, history)
                    self.assertEqual(start, expected)
                    self.assertEqual(message(rows, 3), "Example message")
                    self.assertIsNone(message(rows, 4))
                    return {"user_prompt": message(rows, 3)}

                self.assertEqual(agy.agy_state(tmux, {}, "%9", activity=activity).get("user_prompt"), "Example message")

    def test_capture_rows_keep_interior_blank_lines(self):
        self.assertEqual(agy.screen_rows(" first\r\n\r\nsecond\r\n \r\n"), [" first", "", "second"])
