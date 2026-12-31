"""Direct pane selection, including empty panes and batched terminal input."""
import os, subprocess, sys, time
from unittest.mock import patch

from test_eng import Case, ROOT
import dash


class PaneKeys(Case):
    def setUp(self):
        super().setUp()
        self.nav = dash.Navigation()
        self.data = dash.snapshot()
        self.draw()

    def draw(self, keys=b"", width=140, height=36):
        self.nav.keys(keys)
        frame = dash.picture(self.data, width, height, time.time(), self.nav)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(t for t, _ in row)) for row in frame}, {width})
        self.focus = [t for row in frame for t, colour in row if colour == "focus"]
        return dash.plain(frame)

    def test_keys_label_only_interactive_titles_and_focus_empty_ones(self):
        plain = dash.plain(dash.picture(self.data, 140, 36, time.time()))
        for key, title in zip("abcde", ("Members", "Tasks", "Timers", "Machines", "Typed")):
            with self.subTest(key=key):
                frame = self.draw(key.encode())
                self.assertEqual(self.nav.pane, title)
                self.assertIn(title, self.focus[0])
                self.assertIn(f"[{key}]", self.focus[0])
                self.assertEqual(frame.count(f"[{key}]"), 1)
                self.assertNotIn(f"[{key}]", plain)
                self.assertEqual(self.nav.layout, "C")

    def test_layout_switches_only_for_hidden_targets(self):
        for keys, layout, pane in ((b"LLb", "A", "Tasks"), (b"A", "A", "Members"),
                                   (b"e", "C", "Typed"), (b"llLC", "B", "Timers"),
                                   (b"D", "B", "Machines"), (b"E", "B", "Typed"),
                                   (b"B", "C", "Tasks"), (b"llLl", "C", "Machines")):
            with self.subTest(keys=keys):
                self.draw(keys)
                self.assertEqual((self.nav.layout, self.nav.pane), (layout, pane))

    def test_tab_moves_from_empty_in_order_and_skips_other_empty_panes(self):
        for keys, pane in ((b"b\t", "Machines"), (b"c\x1b[Z", "Members"), (b"e\t", "Members"),
                           (b"e\x1b[Z", "Machines"), (b"\t", "Members"), (b"LLb\t", "Members")):
            self.draw(keys)
            self.assertEqual(self.nav.pane, pane, keys)

    def test_empty_layout_and_tiny_windows(self):
        self.data["machines"] = {}
        self.draw(b"LLL")
        self.assertIsNone(self.nav.pane)
        for width, height in ((24, 4), (30, 3), (28, 2), (20, 1), (1, 1), (140, 36)):
            view = self.draw(b"e", width, height)
            self.assertEqual((self.nav.layout, self.nav.pane), ("B", "Typed"))
            if width >= 20:
                self.assertIn("Typed", view)
            self.assertNotIn("Space details", view)
        self.assertIn("Timers", self.draw(b"Lc", 32, 5))
        self.assertIn("Timers", self.draw(b" \r\nw\x1b[B", 32, 5))
        self.assertIsNone(self.nav.popup)
        self.assertIn("No rows", self.draw())
        self.assertIn("Tab pane", self.draw())
        self.data.update(members={}, leads={})
        self.draw(b"a")
        with patch("dash.member_window") as jump:
            self.nav.keys(b" \r\nw\x1b[B\t\x1b[Z", jump)
            jump.assert_not_called()
        self.assertIsNone(self.nav.popup)
        self.assertEqual(self.nav.pane, "Members")

    def test_refresh_selection_and_popup(self):
        self.draw(b"b")
        self.add("first")
        selected = self.add("second", done_when="selected detail")
        self.data = dash.snapshot()
        self.draw()
        self.assertEqual(self.nav.pane, "Tasks")
        self.draw(b"\x1b[Bda")
        self.assertEqual(self.nav.selected["Tasks"], selected)
        self.add("inserted", priority=1)
        self.data = dash.snapshot()
        self.draw(b"b")
        self.assertIn("selected detail", self.draw(b" "))
        self.data["tasks"] = []
        self.draw(b"aBcDeL")
        self.assertEqual((self.nav.layout, self.nav.pane, self.nav.popup.key), ("C", "Tasks", selected))
        self.draw(b"\x1b[F", 40, 5)
        self.assertGreater(self.nav.scroll, 0)
        self.draw(b" ")
        self.assertIsNone(self.nav.popup)
        self.assertEqual(self.nav.pane, "Tasks")
        self.data = dash.snapshot()
        self.draw(b"EdB")
        self.assertEqual(self.nav.selected["Tasks"], selected)

    def test_private_tmux_empty_and_hidden_shortcuts(self):
        self.add("sample", done_when="detail marker")
        socket = os.path.join(self.dir, "panes")
        def tmux(*args):
            return subprocess.check_output(["tmux", "-S", socket, *args], text=True, timeout=5)
        def wait_for(*words):
            end = time.monotonic() + 8
            while True:
                frame = tmux("capture-pane", "-p", "-t", "test")
                if all(word in frame for word in words):
                    return
                self.assertLess(time.monotonic(), end, frame)
                time.sleep(0.05)
        tmux("-f", "/dev/null", "new-session", "-d", "-s", "test", "-x", "80", "-y", "8",
             sys.executable, os.path.join(ROOT, "eng", "eng.py"), "dash", "--dir", self.team)
        self.addCleanup(tmux, "kill-server")
        wait_for("Members", "C L layout")
        tmux("send-keys", "-t", "test", "L", "L", "L", "e")
        wait_for("[e]", "Typed", "No rows", "B L layout")
        tmux("send-keys", "-t", "test", "b", "Space")
        wait_for("detail marker", "C L layout")
        tmux("send-keys", "-t", "test", "Escape", "d")
        wait_for("[d]", "Machines", "C L layout")
