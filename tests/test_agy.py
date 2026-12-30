"""Synthetic plain tmux captures for the agy observer."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.agy import observe


RULE = "─" * 100


def screen(prompt="> ", footer="? for shortcuts                  Example Model · medium", before=(), after=()):
    return "\n".join((*before, RULE, prompt, RULE, footer, *after)), len(before) + 1


class AgyObservation(unittest.TestCase):
    def test_model_and_effort_come_from_the_live_footer(self):
        before = ("Active model: Earlier Model · low", "> /model", "Choose a model", "Try Another Model · high",
                  RULE, ">", RULE, "? for shortcuts                  Historical Model · high")
        model = "Example  Model + v2 · Lab (Élan)"
        text, prompt_y = screen(footer=f"  ? for shortcuts                    {model} · medium", before=before)
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "idle", "model": model, "effort": "medium"})

    def test_trimmed_prompt_and_trailing_blank_screen_rows(self):
        text, prompt_y = screen(prompt=">", footer="? for shortcuts    Mixed-Case / Model 7", after=("  ", "", "   "))
        self.assertEqual(observe(text.replace("\n", "\r\n"), prompt_y, 2, 0),
                         {"state": "idle", "model": "Mixed-Case / Model 7"})

    def test_drafts_do_not_look_idle_at_home_or_on_a_wrapped_line(self):
        for prompt, dy, x in (("> draft", 0, 2), (">   ", 0, 2), (">   ", 0, 4),
                              ("> draft\n  continuation", 1, 3), ("> \n  ", 1, 2)):
            with self.subTest(prompt=prompt, dy=dy, x=x):
                text, prompt_y = screen(prompt=prompt)
                self.assertEqual(observe(text, prompt_y + dy, x, 0),
                                 {"state": "waiting", "model": "Example Model", "effort": "medium"})

    def test_current_interrupt_hint_is_busy_but_older_transcript_is_ignored(self):
        active = "Working (5s · esc to interrupt)"
        text, prompt_y = screen(before=(active, "Earlier response", ""))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "idle")
        text, prompt_y = screen(before=(active,))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "busy")
        text, prompt_y = screen(footer="Esc to interrupt                  Example Model · high")
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "busy", "model": "Example Model", "effort": "high"})

    def test_modal_and_ambiguous_input_do_not_look_idle(self):
        dialog = "Press Enter to confirm or Esc to cancel"
        text, prompt_y = screen(after=("Continue?", "1. Yes", "2. No", dialog))
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "waiting"})
        text, prompt_y = screen(before=(dialog,))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "waiting")
        text, prompt_y = screen(prompt=">\nUnexpected row")
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "unreadable"})

    def test_no_model_from_unanchored_or_malformed_footers(self):
        cases = (
            ("> ", "Example Model · medium", ()),
            ("> ", "? for shortcuts Example Model · medium", ()),
            ("> ", "? for shortcuts    Example Model · medium   Advertisement", ()),
            ("> ", "? for shortcuts    Example Model ·", ()),
            ("❯ ", "? for shortcuts    Example Model · medium", ()),
            ("> ", "? for shortcuts    Example Model · medium", ("Later transcript",)),
        )
        for prompt, footer, after in cases:
            with self.subTest(prompt=prompt, footer=footer, after=after):
                text, prompt_y = screen(prompt=prompt, footer=footer, after=after)
                self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "unreadable"})

    def test_frame_requires_equal_unbroken_rules_and_an_in_range_cursor(self):
        text, prompt_y = screen()
        cases = ((text.replace(RULE, RULE[:-1], 1), prompt_y, 2),
                 (text.replace(RULE, RULE[:-1] + "x"), prompt_y, 2),
                 (text.replace(RULE, " " + RULE), prompt_y, 2),
                 (text.replace(RULE, "─" * 10), prompt_y, 2),
                 (text.replace(RULE, "─" * 40), prompt_y, 2),
                 (text, prompt_y - 1, 2), (text, prompt_y, 1), (text, prompt_y, len(RULE)),
                 (text, -1, 2), (text, prompt_y, -1), (text, 100, 2))
        for capture, y, x in cases:
            with self.subTest(y=y, x=x, upper=capture.splitlines()[0]):
                self.assertEqual(observe(capture, y, x, 0), {"state": "unreadable"})

    def test_copy_mode_unreadable_and_missing_gone(self):
        text, prompt_y = screen()
        self.assertEqual(observe(text, prompt_y, 2, 1), {"state": "unreadable"})
        self.assertEqual(observe("", 0, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(None, 0, 0, 0), {"state": "gone"})
