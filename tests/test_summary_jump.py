"""Enter and w on a summary go to its only window, or ask which one."""
import unittest
from unittest.mock import patch

import test_eng
import dash
from test_agy_quota_view import NOW, quota, team
from views.navigation import Choice

LEAD, KEYS = ("lead", "lead"), (b"\r", b"\n", b"w")
UP, DOWN = b"\x1b[A", b"\x1b[B"


class SummaryJump(unittest.TestCase):
    def setUp(self):
        window = patch("dash.member_window", return_value="example")
        self.window = window.start()
        self.addCleanup(window.stop)
        self.screen = dash.Screen(False)
        self.nav = self.screen.nav

    def show(self, *quotas, lead=None, drop=(), names=None):
        data = team(*quotas)
        if lead:
            data["leads"], data["lead_context"] = {"lead": "%1"}, {"lead": dict(agy_quota=lead)}
        for who in drop:
            del data["members"][who]
        data["names"].update(names or {})
        self.nav.bind([dash.members_part(data, NOW, 120)])

    def select(self, key):
        self.nav.selected["Members"] = ("agy_quota", key)

    def shared(self, **more):
        self.show(*[quota(account="opaque")] * 3, lead=quota(account="opaque"), **more)

    def footer(self):
        return dash.plain(dash.navigation_footer(self.nav, 120, 36, 0))

    def popup(self, height=20):
        return self.nav.overlay([[(" " * 80, "")] for _ in range(height)], 80)

    def focused(self):
        return [t.strip("│ ") for row in self.popup() for t, colour in row if colour == "focus" and "│" in t]

    def test_one_member_or_lead_goes_at_once(self):
        for lead, key in ((None, "m0"), (quota(account="x"), LEAD)):
            for press in KEYS:
                for found in ("example", None):
                    with self.subTest(key=key, press=press, found=found):
                        self.show(quota(), lead=lead)
                        self.select(key)
                        self.nav.hint = ""
                        self.assertIn("Enter/w window", self.footer())
                        self.window.reset_mock()
                        self.window.return_value = found
                        self.screen.keys(press)
                        self.window.assert_called_once_with(key, switch=True)
                        self.assertIsNone(self.nav.popup)
                        self.assertEqual(self.nav.hint, "" if found else "No window in this session")

    def test_shared_account_asks_first_and_goes_to_the_chosen_one(self):
        self.shared()
        for press in KEYS:
            for moves, key, name in ((b"", LEAD, "lead"), (DOWN, "m0", "worker-m0"), (DOWN * 9, "m2", "worker-m2"),
                                     (DOWN * 3 + UP, "m1", "worker-m1")):
                with self.subTest(press=press, key=key):
                    self.select(LEAD)
                    self.window.reset_mock()
                    self.assertIn("Enter/w choose window", self.footer())
                    self.screen.keys(press * 3)      # a repeated key in one read only opens the choice
                    self.window.assert_not_called()
                    self.assertIn("Enter/w window ↑↓ choose Esc cancel", self.footer())
                    self.screen.keys(moves)
                    self.assertEqual(self.focused(), [name])
                    self.screen.keys(press)
                    self.window.assert_called_once_with(key, switch=True)
                    self.assertIsNone(self.nav.popup)

    def test_escape_cancels_and_space_still_shows_the_limits(self):
        self.shared()
        self.select(LEAD)
        self.screen.keys(b"w")
        self.screen.keys(b"\x1b")
        self.assertIsNone(self.nav.popup)
        self.screen.keys(b" ")
        self.assertNotIsInstance(self.nav.popup, Choice)
        self.assertIn("Used by   lead, worker-m0, worker-m1, worker-m2", self.nav.popup.details)
        for press in KEYS:
            self.screen.keys(press)
        self.assertNotIsInstance(self.nav.popup, Choice)
        self.window.assert_not_called()

    def test_choice_follows_names_and_never_moves_to_another_member(self):
        self.shared()
        self.select(LEAD)
        self.screen.keys(b"w")
        self.screen.keys(DOWN * 2)
        self.shared(drop=("m0",), names={"m1": "renamed"})
        self.assertEqual(self.focused(), ["renamed"])
        self.assertNotIn("worker-m0", dash.plain(self.popup()))
        self.shared(drop=("m0", "m1"))
        self.assertEqual(self.focused(), [])
        for press in KEYS:
            self.screen.keys(press)
        self.window.assert_not_called()
        self.screen.keys(DOWN)
        self.assertEqual(self.focused(), ["lead"])
        self.nav.bind([])
        self.screen.keys(DOWN + b"w")
        self.popup()
        self.window.assert_not_called()

    def test_choice_keeps_a_member_whose_reading_is_gone(self):
        self.show(quota(account="x"), quota(account="x"))
        self.select("m0")
        self.screen.keys(b"w")
        self.screen.keys(DOWN)
        self.show(quota(account="x"), None)
        self.assertEqual(self.focused(), ["worker-m1"])
        self.screen.keys(b"w")
        self.window.assert_called_once_with("m1", switch=True)

    def test_small_choice_keeps_the_chosen_name_visible_and_hides_the_account(self):
        self.show(*[quota(account="opaque")] * 9)
        self.select("m0")
        self.screen.keys(b"w")
        for n in range(9):
            text = dash.plain(self.popup(6))
            self.assertIn(f"worker-m{n}", text)
            self.assertNotIn("opaque", text)
            self.screen.keys(DOWN)


if __name__ == "__main__":
    unittest.main()
