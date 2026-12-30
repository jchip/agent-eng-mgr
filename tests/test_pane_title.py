"""Pane titles are confined to the dashboard's own private tmux pane."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
import window


@unittest.skipUnless(shutil.which("tmux"), "tmux is unavailable")
class PaneTitle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.socket = str(Path(self.tmp.name) / "socket")
        self.base = ["tmux", "-N", "-S", self.socket]
        subprocess.run(["tmux", "-f", "/dev/null", "-S", self.socket, "new-session", "-d", "-s", "test", "/bin/sh"], check=True)
        self.addCleanup(lambda: subprocess.run(self.base + ["kill-server"], capture_output=True))
        self.pane = self.tmux("display-message", "-p", "#{pane_id}")
        self.tmux("select-pane", "-t", self.pane, "-T", "before")
        self.other = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "/bin/sh")
        self.tmux("select-pane", "-t", self.other, "-T", "other")

    def tmux(self, *args):
        return subprocess.run(self.base + list(args), check=True, capture_output=True, text=True).stdout.strip()

    def title(self, pane):
        return self.tmux("display-message", "-p", "-t", pane, "#{pane_title}")

    def wait_for(self, path):
        until = time.monotonic() + 5
        while not path.exists() and time.monotonic() < until:
            time.sleep(.02)
        self.assertTrue(path.exists(), str(path))

    def exercise(self, change=False, previous="before"):
        self.tmux("select-pane", "-t", self.pane, "-T", previous.replace("#", "##"))
        ready, done = (Path(self.tmp.name) / name for name in ("ready", "done"))
        script = Path(self.tmp.name) / "child.py"
        script.write_text('''import os, sys\nfrom pathlib import Path\nsys.path.insert(0, sys.argv[1])\nimport window\nwith window.dashboard_title(sys.stdout):\n Path(sys.argv[2]).touch()\n while not Path(sys.argv[3]).exists():\n  import time; time.sleep(.02)\nPath(sys.argv[4]).touch()\n''')
        import shlex
        args = [sys.executable, str(script), str(Path(window.__file__).parent), str(ready), str(Path(self.tmp.name) / "go"), str(done)]
        self.tmux("send-keys", "-t", self.pane, " ".join(map(shlex.quote, args)), "Enter")
        self.wait_for(ready)
        self.assertEqual(self.title(self.pane), "AEM")
        self.assertEqual(self.title(self.other), "other")
        if change:
            self.tmux("select-pane", "-t", self.pane, "-T", "changed")
        (Path(self.tmp.name) / "go").touch()
        self.wait_for(done)
        self.assertEqual(self.title(self.pane), "changed" if change else previous)
        self.assertEqual(self.title(self.other), "other")

    def test_set_and_restore_own_pane(self):
        self.exercise()

    def test_restore_literal_tmux_formats(self):
        self.exercise(previous="literal #{window_name} #T ##")

    def test_preserve_later_title(self):
        self.exercise(change=True)

    def test_invalid_identity_is_ignored(self):
        with patch.dict(os.environ, {"TMUX": self.socket + ",1,0", "TMUX_PANE": self.pane}):
            with window.dashboard_title(sys.stdout):
                self.assertEqual(self.title(self.pane), "before")

    def test_missing_tmux_is_ignored(self):
        with patch.dict(os.environ, {"TMUX": self.socket + ",1,0", "TMUX_PANE": self.pane}), patch("window.subprocess.run", side_effect=FileNotFoundError):
            with window.dashboard_title(sys.stdout):
                pass

class RestoreIdentity(unittest.TestCase):
    def test_changed_server_or_terminal_is_not_restored(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        for changed in ("2 /dev/ttys001 AEM", "1 /dev/ttys002 AEM"):
            with self.subTest(changed=changed):
                responses = ["1 /dev/ttys001\n", "before\n", "", changed + "\n", ""]
                with patch.dict(os.environ, {"TMUX": "/tmp/socket,1,0", "TMUX_PANE": "%1"}), \
                     patch("window.os.ttyname", return_value="/dev/ttys001"), \
                     patch("window.subprocess.run", side_effect=[SimpleNamespace(stdout=x) for x in responses]) as run:
                    with window.dashboard_title(MagicMock()):
                        pass
                    self.assertEqual(run.call_count, 4)


class DashboardWiring(unittest.TestCase):
    def test_interactive_watch_uses_title_for_direct_and_embedded_dashboards(self):
        from contextlib import nullcontext
        from unittest.mock import MagicMock
        import dash
        for own in (True, False):
            with self.subTest(own=own):
                stdin, stdout = MagicMock(), MagicMock()
                stdin.isatty.return_value = own
                stdout.isatty.return_value = True
                stdin.fileno.return_value, stdout.fileno.return_value = 3, 4
                source = MagicMock()
                with patch.object(dash.sys, "stdin", stdin), patch.object(dash.sys, "stdout", stdout), \
                     patch.object(dash, "folder", return_value="/tmp"), patch.object(dash, "_configured", return_value=source), \
                     patch.object(dash.window, "dashboard_title", return_value=nullcontext()) as title, \
                     patch.object(dash, "keys_quiet", return_value=nullcontext()), \
                     patch.object(dash, "Screen") as screen, patch.object(dash.signal, "signal"), \
                     patch.object(dash.os, "get_terminal_size", return_value=(80, 24)), \
                     patch.object(dash.select, "select", return_value=([3], [], [])), \
                     patch.object(dash.os, "read", return_value=b""), patch.object(dash, "painted", return_value=""):
                    dash.watch()
                    title.assert_called_once_with(stdout)

    def test_noninteractive_watch_does_not_set_title(self):
        from unittest.mock import MagicMock
        import dash
        stdout = MagicMock()
        stdout.isatty.return_value = False
        with patch.object(dash.sys, "stdout", stdout), patch.object(dash, "folder", return_value="/tmp"), \
             patch.object(dash, "_configured"), patch.object(dash.window, "dashboard_title") as title, \
             patch.object(dash, "snapshot"), patch.object(dash, "picture"), patch.object(dash, "plain"):
            dash.watch()
            title.assert_not_called()
