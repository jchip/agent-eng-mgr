"""Tell the agy hint from typed text in styled tmux rows."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.agy import observe
from agents.agy_hint import AUTO_PROMPT, auto_hint, plain_capture

HINT = AUTO_PROMPT[2:]
RULE = "─" * 100


class Hint(unittest.TestCase):
    def shown(self, row, before="old"):
        styled = f"{before}\n{row}\nend"
        return auto_hint(plain_capture(styled).split("\n"), 1, styled)

    def test_the_whole_hint_has_one_style_that_differs_from_the_prompt(self):
        self.assertTrue(self.shown(f"> \033[2m{HINT}\033[0m"))
        self.assertTrue(self.shown(f"\033[94m> \033[90m{HINT}\033[39m"))
        self.assertTrue(self.shown(f"> \033[90m{HINT}     \033[39m"))
        for row in (AUTO_PROMPT, f"\033[90m{AUTO_PROMPT}\033[39m", f"\033[2m{AUTO_PROMPT}\033[0m",
                    f"> \033[90m{HINT[:20]}\033[39m{HINT[20:]}", f"> {HINT[:4]}\033[90m{HINT[4:]}\033[39m",
                    f"> \033[2m{HINT[:-1]}\033[0m)", f"> \033[90m{HINT} x\033[39m", f"> \033[90m{HINT[:-1]}\033[39m",
                    f"\033[7m>\033[0m \033[90m{HINT}\033[39m"):
            with self.subTest(row=row):
                self.assertFalse(self.shown(row))

    def test_a_style_carries_over_from_an_earlier_row(self):
        self.assertFalse(self.shown(AUTO_PROMPT, before="\033[90mold"))
        self.assertFalse(self.shown(f"> \033[90m{HINT}", before="\033[41mold"))
        self.assertTrue(self.shown(f"> \033[90m{HINT}", before="\033[41mold\033[49m"))
        self.assertTrue(self.shown(f"\033[39m> \033[90m{HINT}", before="\033[90mold"))

    def test_links_and_curly_underlines_in_the_history_are_not_text(self):
        for link in ("\033]8;;https://example.com\033\\page\033]8;;\033\\", "\033[4:3mpage\033[0m"):
            with self.subTest(link=link):
                self.assertEqual(plain_capture(link), "page")
                self.assertTrue(self.shown(f"> \033[90m{HINT}\033[39m", before=link))

    def test_footer_decides_between_idle_busy_and_unknown(self):
        def state(footer, above="old"):
            rows = [above, RULE, AUTO_PROMPT, RULE, footer]
            styled = "\n".join([*rows[:2], f"\033[94m>\033[39m \033[90m{HINT}\033[39m", *rows[3:]])
            return observe("\n".join(rows), 2, 2, 0, styled=styled)["state"]

        for label in ("auto · Example Model · high", "auto · Example · Lab · high", "Example Model · high", "Example Model"):
            with self.subTest(label=label):
                self.assertEqual(state("? for shortcuts    " + label), "idle")
                self.assertEqual(state("esc to interrupt    " + label), "busy")
        self.assertEqual(state("? for shortcuts    other · Example Model · high"), "waiting")
        self.assertEqual(state("? for shortcuts    auto · Example Model · high", "Working (5s · esc to interrupt)"), "busy")
        self.assertEqual(state("Example"), "unreadable")


if __name__ == "__main__":
    unittest.main()
