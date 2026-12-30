import re
from unittest.mock import patch

from test_eng import Case, eng
import dash


class Layouts(Case):
    def setUp(self):
        with patch("window.server", return_value=None):
            super().setUp()
        self.screen = dash.Screen(False)

    def draw(self, keys=b"", width=180, height=42):
        self.screen.keys(keys)
        frame = self.screen.lines(width, height)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(text for text, _ in row)) for row in frame}, {width})
        return dash.plain(frame).split("\n")

    def test_default_and_cycle_show_only_the_layout_panes(self):
        self.add("x" * 110 + " task tail")
        with eng.data() as db:
            db.execute("""INSERT INTO notice (at, mark, key, text, helper, types, typed)
                          VALUES (1, 'ACT', 'sample', ?, '', 'next', 1)""",
                       ("x" * 110 + " typed tail",))
        panes = ("Members", "Tasks", "Timers", "Machines", "Typed", "Nothing needs the lead")
        for keys, layout, visible, tail in ((b"", "C", panes, ""),
                                            (b"L", "A", panes[:2], "task tail"),
                                            (b"l", "B", panes[2:5], "typed tail"),
                                            (b"L", "C", panes, "")):
            with self.subTest(layout=layout):
                rows = self.draw(keys)
                body = "\n".join(rows[1:-1])
                for pane in panes:
                    self.assertEqual(pane in body, pane in visible, pane)
                self.assertIn(tail, body)
                self.assertRegex(rows[0], r"\d{2}:\d{2}:\d{2}")
                self.assertRegex(rows[-1], rf"\b{layout}\s+L layout\b")
                if layout == "B":
                    self.draw(b"\t")
                    self.assertEqual(self.screen.nav.pane, "Typed")
                    self.draw(b"\x1b[Z")
                    self.assertEqual(self.screen.nav.pane, "Machines")

    def test_batched_keys_skip_hidden_and_empty_panes_and_keep_task_selection(self):
        question = self.add("example question")
        self.gets("ada", question)
        eng.report("ada", question, "QUESTION", "example question")
        self.add("first task")
        self.add("second task", done_when="selected detail")
        self.draw()
        self.draw(b"l\t\x1b[B")
        self.assertEqual(self.screen.nav.pane, "Tasks")
        self.draw(b"L\x1b[Z\t")
        self.assertEqual(self.screen.nav.pane, "Machines")
        self.assertEqual(list(self.screen.nav.panes), ["Machines"])
        self.draw(b"lL\t", width=48, height=8)
        self.assertEqual(self.screen.nav.pane, "Tasks")
        self.assertIn("selected detail", "\n".join(self.draw(b" ", width=48, height=8)))

    def test_layout_key_and_window_keys_do_not_act_inside_details(self):
        self.add("task", done_when="example detail")
        self.draw()
        with patch("dash.member_window", return_value="example window") as jump:
            def assert_actionless(keys):
                popup, layout = self.screen.nav.popup, self.screen.nav.layout
                for key in keys:
                    self.draw(key)
                    self.assertIs(self.screen.nav.popup, popup, key)
                    self.assertEqual(self.screen.nav.layout, layout, key)
                    jump.assert_not_called()

            self.draw(b"Lw")
            jump.assert_called_once_with(("lead", "lead"), switch=True)
            for key in (b"\r", b"\n"):
                with self.subTest(key=key):
                    jump.reset_mock()
                    self.draw(key)
                    jump.assert_called_once_with(("lead", "lead"), switch=True)
                    self.assertIsNone(self.screen.nav.popup)

            self.draw(b" ")
            self.assertIsNotNone(self.screen.nav.popup)
            jump.reset_mock()
            assert_actionless((b"\r", b"\n", b"w", b"L", b"l"))
            self.draw(b" ")
            self.assertIsNone(self.screen.nav.popup)

            self.draw(b"\t")
            assert_actionless((b"\r", b"\n", b"w"))
            opened = self.draw(b" ")
            self.assertIn("example detail", "\n".join(opened))
            assert_actionless((b"L", b"l", b"\r", b"\n", b"w"))
            self.draw(b"\x1b\x1b[ZL\r")
            jump.assert_not_called()
            self.assertIsNone(self.screen.nav.popup)
            assert_actionless((b"\r", b"\n", b"w"))
        self.assertEqual(self.screen.nav.pane, "Machines")

    def test_compact_layout_tabs_between_panes_and_expands_on_resize(self):
        self.add("example task")
        rows = self.draw(b"L", width=34, height=4)
        self.assertRegex(rows[0], r"\d{2}:\d{2}:\d{2}")
        self.assertIn("Members", rows[1])
        self.assertNotIn("Tasks", "\n".join(rows))
        rows = self.draw(b"\t", width=34, height=4)
        self.assertIn("Tasks", rows[1])
        self.assertNotIn("Members", "\n".join(rows))
        expanded = "\n".join(self.draw(width=140, height=40))
        self.assertIn("Members", expanded)
        self.assertIn("Tasks", expanded)
        self.assertEqual(self.screen.nav.pane, "Tasks")

    def test_empty_layout_still_cycles_at_small_sizes(self):
        with patch("window.server", return_value=None):
            self.new_team("empty", machines={})
        self.draw()
        rows = self.draw(b"Ll\t\x1b[Z", width=24, height=6)
        self.assertIsNone(self.screen.nav.pane)
        self.assertRegex(rows[0], r"\d{2}:\d{2}:\d{2}")
        self.assertIn("No rows", "\n".join(rows))
        self.assertRegex("\n".join(rows[-2:]), r"\bB\s+L")
        for width, height in ((1, 1), (12, 2), (20, 4), (200, 50)):
            self.draw(width=width, height=height)
        rows = self.draw(b"L", width=30, height=6)
        self.assertEqual(self.screen.nav.pane, "Members")
        self.assertRegex(rows[-1], r"\bC\s+L")
        self.assertTrue(any(re.search(r"\d{2}:\d{2}:\d{2}", row) for row in rows))
