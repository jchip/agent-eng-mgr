"""Summary rows in Members show details, but have no terminal window."""
import unittest
from unittest.mock import patch

import test_eng
import dash
from views.navigation import Row

LEAD, MEMBER = ("lead", "lead"), "m"
SUMMARIES = ("summary", MEMBER), ("summary", LEAD)


class SummaryRows(unittest.TestCase):
    def screen(self, key):
        screen = dash.Screen(False)
        rows = [Row([(str(k), "")], k, "Sample title", "sample detail") for k in (LEAD, MEMBER, *SUMMARIES)]
        screen.nav.bind([("", "Members", "blue", "", rows)])
        screen.nav.selected["Members"] = key
        return screen

    def test_window_keys_do_nothing_on_a_summary(self):
        for key in SUMMARIES:
            for press in (b"\r", b"\n", b"w"):
                with self.subTest(key=key, press=press), patch("dash.member_window", return_value=None) as window:
                    screen = self.screen(key)
                    self.assertFalse(screen.keys(press))
                    window.assert_not_called()
                    self.assertEqual((screen.nav.hint, screen.nav.popup), ("", None))
                    self.assertEqual(screen.nav.selected["Members"], key)

    def test_space_opens_a_summary_without_a_location(self):
        for key in SUMMARIES:
            with self.subTest(key=key), patch("dash.member_window", return_value="example") as window:
                screen = self.screen(key)
                screen.keys(b" ")
                window.assert_not_called()
                self.assertEqual((screen.nav.popup.key, screen.nav.popup.title), (key, "Sample title"))
                self.assertEqual(screen.nav.popup.details, ["sample detail"])

    def test_members_and_leads_keep_their_window(self):
        for key in (LEAD, MEMBER):
            for press in (b"\r", b"\n", b"w"):
                with self.subTest(key=key, press=press), patch("dash.member_window", return_value=None) as window:
                    screen = self.screen(key)
                    screen.keys(press)
                    window.assert_called_once_with(key, switch=True)
                    self.assertEqual(screen.nav.hint, "No window in this session")
            with self.subTest(key=key, press="space"), patch("dash.member_window", return_value="example") as window:
                screen = self.screen(key)
                screen.keys(b" ")
                window.assert_called_once_with(key)
                self.assertEqual(screen.nav.popup.details, ["terminal   example", "sample detail"])

    def test_footer_offers_the_window_only_where_the_keys_work(self):
        for key, offered in ((LEAD, True), (MEMBER, True), *((key, False) for key in SUMMARIES)):
            for height in (36, 10):
                with self.subTest(key=key, height=height):
                    text = dash.plain(dash.navigation_footer(self.screen(key).nav, 120, height, 0))
                    self.assertIn("Space details", text)
                    self.assertEqual("Enter/w window" in text, offered)

    def test_footer_follows_the_arrows(self):
        screen = self.screen(MEMBER)
        for press, offered in ((b"\x1b[B", False), (b"\x1b[A", True)):
            screen.keys(press)
            self.assertEqual("Enter/w window" in dash.plain(dash.navigation_footer(screen.nav, 120, 36, 0)), offered)


if __name__ == "__main__":
    unittest.main()
