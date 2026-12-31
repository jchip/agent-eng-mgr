import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from test_window import Windows, eng
import loop
import window


class PaneListing(TestCase):
    def test_skips_missing_and_malformed_entries(self):
        listing = ("%1 101\n%2 \n\n102\ninvalid 101\n%3 0\n%4 103 extra\n"
                   "%5 unknown\n%6 -104\n%7 105\n")
        ps = SimpleNamespace(stdout="101 1 t1\n110 101 t1\n102 0 t2\n0 0 ??\n103 1 t3\n104 1 t4\n105 1 t5\n")
        with patch("window.tmux", return_value=listing), patch("window.subprocess.run", return_value=ps):
            seat = window.seats({})

        self.assertEqual(seat(101), ("%1", 0))
        self.assertEqual(seat(110), ("%1", 1))
        self.assertEqual(seat(105), ("%7", 0))
        for pid in (0, 102, 103, 104):
            with self.subTest(pid=pid):
                self.assertEqual(seat(pid), (None, 0))


class DeadPane(Windows):
    def test_live_member_is_discovered_alongside_retained_exited_pane(self):
        live = self.window("ada", "-e", "SESSION_NAME=ada")
        self.tmux("set-window-option", "-g", "remain-on-exit", "on")
        exited = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", sys.executable, "-c", "pass")
        self.assertTrue(exited)
        self.until(lambda: self.tmux("display-message", "-p", "-t", exited, "#{pane_dead}") == "1")
        cfg = eng.team()
        cfg["members"]["ada"].pop("pane")
        tmux = window.tmux

        def listing_with_empty_pid(cfg, *args):
            if args == ("list-panes", "-a", "-F", "#{pane_id} #{pane_pid}"):
                # Some tmux versions keep the old PID in a retained pane.
                return tmux(cfg, *args[:-1], "#{pane_id} #{?pane_dead,,#{pane_pid}}")
            return tmux(cfg, *args)

        rows = listing_with_empty_pid(cfg, "list-panes", "-a", "-F", "#{pane_id} #{pane_pid}")
        self.assertIn([exited], [row.split() for row in rows.splitlines()])
        with patch("window.tmux", listing_with_empty_pid):
            placed = loop.placed(cfg)
        self.assertEqual(placed["members"]["ada"]["pane"], live)
        self.assertNotIn("ada", placed["numbered"])
        self.assertNotIn("ada", placed["lost"])
