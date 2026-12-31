"""The selected slash command between the paired rules of the composer. Only the exact menu and the same rules pass."""
import unittest
from unittest.mock import Mock

import test_codex_bars as bars
from agents import codex_input
from agents.codex_input import Refused, wait_for_echo
from domain.values import ActionKind, FixedLine

RULE, STATUS, HINTS, WIDTH = bars.RULE, bars.FOOTER_ROW, bars.HINTS_ROW, bars.WIDTH
CLEAR = "› /clear  clear the terminal and start a new chat"
COMPACT = "› /compact  summarize the conversation"
HISTORY = ("• First reply", "", "• Second reply")


class SlashBars(unittest.TestCase):
    frame = bars.Busy.frame

    def idle(self, history=HISTORY, top=RULE, bottom=RULE, footer=(STATUS, HINTS)):
        return self.frame(*bars.ruled(codex_input._PLACEHOLDER, above=history, top=top, bottom=bottom, footer=footer))

    def menu(self, line="/clear", choice=CLEAR, *, history=HISTORY, top=RULE, bottom=RULE, footer=(STATUS,), below=(), text=None):
        above = (*history, choice) if choice is not None else history
        rows, y = bars.ruled("› " + (text or line), *below, above=above, top=top, bottom=bottom, footer=footer)
        return self.frame(rows, y, 2 + len(line))

    def echoes(self, frame, idle=None, line="/clear"):
        return frame.echo(idle or self.idle(), line, 2 + len(line))

    def test_the_selected_command_between_the_same_rules_is_verified(self):
        self.assertIsNotNone(self.idle().idle())
        self.assertTrue(self.echoes(self.menu()))
        self.assertTrue(self.echoes(self.menu("/compact", COMPACT), line="/compact"))
        self.assertTrue(self.echoes(self.menu(top="", bottom=""), self.idle(top="", bottom="")))
        self.assertTrue(self.echoes(self.menu(history=HISTORY[2:])))        # the menu displaced the top rows

    def test_the_rules_must_be_an_exact_pair_in_both_frames(self):
        short, plain = RULE[1:], self.idle(top="", bottom="")
        self.assertIsNotNone(plain.idle())
        for name, seen, idle in (("rules appear", self.menu(), plain), ("rules vanish", self.menu(top="", bottom=""), None),
                                 ("no top", self.menu(top=""), None), ("no bottom", self.menu(bottom=""), None),
                                 ("short", self.menu(top=short, bottom=short), None), ("short top", self.menu(top=short), None),
                                 ("other char", self.menu(top="━" * WIDTH, bottom="━" * WIDTH), None),
                                 ("text above", self.menu(top="• text"), None),
                                 ("text above without rules", self.menu(top="• text", bottom=""), plain)):
            with self.subTest(name):
                self.assertFalse(self.echoes(seen, idle))

    def test_mere_text_or_another_choice_is_never_verified(self):
        for name, seen in {"no menu": self.menu(choice=None), "not selected": self.menu(choice="  " + CLEAR[2:]),
                           "other command": self.menu(choice=COMPACT), "longer command": self.menu(choice=CLEAR.replace("/clear", "/clearall")),
                           "other description": self.menu(choice="› /clear  something else"), "no description": self.menu(choice="› /clear"),
                           "more words": self.menu(choice=CLEAR + " now"), "other text": self.menu(text="/cleat"),
                           "more text": self.menu(text="/clear now"), "second row": self.menu(below=("  more",)),
                           "gap": self.menu(history=(*HISTORY, CLEAR), choice=""), "row between": self.menu(history=(*HISTORY, CLEAR), choice="  /other  x"),
                           "rule between": self.menu(history=(*HISTORY, CLEAR), choice=RULE)}.items():
            with self.subTest(name):
                self.assertFalse(self.echoes(seen))
        self.assertFalse(self.echoes(self.menu("/compact", CLEAR), line="/compact"))

    def test_the_history_and_status_must_be_the_same(self):
        for name, seen in {"new reply": self.menu(history=(*HISTORY, "• Third reply")), "other reply": self.menu(history=("• First reply", "", "• Other")),
                           "no history": self.menu(history=()),
                           "thread": self.menu(footer=(STATUS.replace(bars.THREAD, bars.THREAD[:-1] + "0"),)),
                           "state": self.menu(footer=(STATUS.replace("Ready", "Working"),)), "no status": self.menu(footer=("",))}.items():
            with self.subTest(name):
                self.assertFalse(self.echoes(seen))
        long = tuple(f"• Reply {n}" for n in range(9))
        self.assertTrue(self.echoes(self.menu(history=long[-1:]), self.idle(long)))
        self.assertFalse(self.echoes(self.menu(history=("",) * 4 + long[-1:]), self.idle(long)))     # more lost than the menu moved
        self.assertFalse(self.echoes(self.menu(history=(RULE, *HISTORY))))

    def test_the_sender_returns_only_the_verified_menu(self):
        line = FixedLine(ActionKind.CLEAR, "ben")
        for seen, good in ((self.menu(), True), (self.menu(choice=None), False), (self.menu(top=""), False)):
            with self.subTest(good=good):
                delivery = Mock(deadline=float("inf"))
                delivery.capture.return_value = seen
                if good:
                    self.assertEqual(wait_for_echo(delivery, None, self.idle(), line, 8, len), seen)
                else:
                    with self.assertRaises(Refused):
                        wait_for_echo(delivery, None, self.idle(), line, 8, len)
                delivery.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
