"""The Plugins pane uses the same layout and navigation as the other panes."""
import json
from pathlib import Path
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
import dash


class PluginLayout(Case):
    def setUp(self):
        super().setUp()
        self.add("Sample task")
        self.now = time.time()
        self.data = dash.snapshot()
        self.data.update(checks=[], typed=[{"id": 1, "typed": self.now, "types": "next", "member": None,
                                          "task": None, "text": "Sample entry"}])
        self.nav = dash.Navigation()
        self.draw()

    def rows(self, *names):
        self.data["checks"] = [{"name": name, "run": ["sample", f"inspect {name}"]} for name in names]
        self.draw()

    def draw(self, keys=b"", width=140, height=40, *, interactive=True):
        nav = self.nav if interactive else None
        if nav:
            nav.keys(keys)
        frame = dash.picture(self.data, width, height, self.now, nav)
        self.assertEqual(len(frame), height)
        self.assertTrue(all(dash.cells("".join(t for t, _ in row)) == width for row in frame))
        self.focus = [t for row in frame for t, colour in row if colour == "focus"]
        return dash.plain(frame)

    def test_plugins_follow_typed_in_full_and_secondary_layouts(self):
        for width, height in ((80, 24), (85, 42), (140, 24), (140, 40)):
            with self.subTest(size=(width, height)):
                for key, layout in ((b"", "C"), (b"ll", "A"), (b"L", "B"), (b"l", "C")):
                    frame = self.draw(key, width, height)
                    self.assertEqual(self.nav.layout, layout)
                    if layout == "A":
                        self.assertNotIn("Plugins", frame)
                    else:
                        self.assertEqual(frame.count("[f]"), 1)
                        self.assertLess(frame.index("Typed"), frame.index("Plugins"))
                plain = self.draw(width=width, height=height, interactive=False)
                self.assertLess(plain.index("Typed"), plain.index("Plugins"))
                self.assertNotIn("[f]", plain)

    def test_direct_keys_focus_even_empty_and_tab_skips_empty(self):
        for keys, layout, pane in ((b"f", "C", "Plugins"), (b"lF", "C", "Plugins"),
                                   (b"lllF", "B", "Plugins"), (b"\x1b[Z", "B", "Typed"),
                                   (b"\t", "B", "Machines"), (b"f\t", "B", "Machines")):
            with self.subTest(keys=keys):
                frame = self.draw(keys)
                self.assertEqual((self.nav.layout, self.nav.pane), (layout, pane))
                if pane == "Plugins":
                    self.assertIn("[f]", self.focus[0])
                    self.assertIn("No rows", frame)
        self.rows("sample plugin")
        self.draw(b"e\t")
        self.assertEqual(self.nav.pane, "Plugins")
        self.draw(b"\x1b[Z")
        self.assertEqual(self.nav.pane, "Typed")

    def test_plugin_selection_survives_refresh_and_details_block_shortcuts(self):
        self.rows("first plugin", "selected plugin")
        self.draw(b"f\x1b[F")
        self.assertEqual(self.nav.selected["Plugins"], ("check", "selected plugin"))
        self.rows("inserted plugin", "selected plugin", "first plugin")
        self.assertIn("inspect selected plugin", self.draw(b" "))
        popup = self.nav.popup
        self.draw(b"aeF\tl\r")
        self.assertIs(self.nav.popup, popup)
        self.assertEqual((self.nav.layout, self.nav.pane), ("C", "Plugins"))
        self.draw(b"\x1blllf")
        self.assertEqual((self.nav.layout, self.nav.pane, self.nav.index()), ("B", "Plugins", 1))
        self.assertIn("inspect selected plugin", self.draw(b" "))
        self.draw(b"\x1bb ")
        popup = self.nav.popup
        self.assertIsNotNone(popup)
        self.draw(b"fF")
        self.assertIs(self.nav.popup, popup)
        self.assertEqual((self.nav.layout, self.nav.pane), ("C", "Tasks"))

    def test_focus_only_changes_row_style_in_every_pane(self):
        self.data["dead"] = ["Sample alert"]
        self.rows("検査")
        for width, height in ((24, 24), (48, 24), (140, 40)):
            for layout in "ABC":
                self.nav.layout = layout
                frame = self.draw(width=width, height=height).splitlines()
                for _ in self.nav.panes:
                    pane = self.nav.pane
                    with self.subTest(width=width, layout=layout, pane=pane):
                        title, selected = self.focus
                        self.assertIn(pane, title)
                        self.assertTrue(selected.strip())
                        index = next(i for i, row in enumerate(frame) if selected.rstrip() in row)
                        before = frame[index]
                        frame = self.draw(b"\t", width, height).splitlines()
                        self.assertNotEqual(self.nav.pane, pane)
                        self.assertEqual(frame[index], before)

    def test_focused_row_survives_compact_and_full_layout_boundaries(self):
        self.data["dead"] = [f"Notice {i}" for i in range(5)]
        self.rows(*(f"plugin-{i:02d}" for i in range(24)))
        self.draw(b"f\x1b[F")
        for width, height in ((1, 1), (25, 1), (25, 2), (40, 3), (80, 16), (80, 17), (80, 18),
                              (129, 17), (130, 17), (130, 35), (130, 36)):
            with self.subTest(layout="C", size=(width, height)):
                frame = self.draw(width=width, height=height)
                if width >= 25:
                    self.assertIn("Plugins", frame)
                if height >= 2:
                    self.assertTrue(self.focus[1].startswith("plugin-23 "))
        self.draw(b"lllf")
        for width, height in ((28, 2), (30, 3), (32, 4), (80, 8), (130, 36)):
            with self.subTest(layout="B", size=(width, height)):
                self.draw(width=width, height=height)
                self.assertEqual((self.nav.layout, self.nav.pane), ("B", "Plugins"))
                self.assertTrue(self.focus[1].startswith("plugin-23 "))

    def test_private_tmux_uses_the_configured_plugin_renderer(self):
        config = eng.team()
        config["checks"] = [{"name": "example-check", "run": ["sample", "fixture command"], "enabled": False}]
        eng.config("lead", json.dumps(config))
        socket = Path(self.dir, "plugins")

        def tmux(*args):
            return subprocess.check_output(["tmux", "-S", str(socket), *args], text=True, timeout=5)

        def wait_for(*words):
            deadline = time.monotonic() + 8
            while True:
                screen = tmux("capture-pane", "-p", "-e", "-t", "sample")
                if all(word in screen for word in words):
                    return
                self.assertLess(time.monotonic(), deadline, screen)
                time.sleep(0.05)

        tmux("-f", "/dev/null", "new-session", "-d", "-s", "sample", "-x", "80", "-y", "9",
             sys.executable, str(Path(ROOT, "eng", "eng.py")), "dash", "--dir", self.team)
        self.addCleanup(tmux, "kill-server")
        wait_for("Members", "C L layout")
        tmux("send-keys", "-t", "sample", "L", "F")
        focused = "46mexample-check "  # Cyan background begins at the first character.
        wait_for("[f]", focused, "C L layout")
        tmux("send-keys", "-t", "sample", "Space")
        wait_for("Plugin · example-check", "fixture command")
        tmux("send-keys", "-t", "sample", "Escape", "L", "L", "L", "f")
        wait_for("[f]", focused, "B L layout")
