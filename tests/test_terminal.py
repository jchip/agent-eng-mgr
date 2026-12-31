"""Terminal selection and guarded input on private tmux servers."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))

from agents import terminal
from agents.shell import FIELDS, FRAME, LOOP, LaunchLine, loop_command
from agents.tmux import Tmux
from domain.config import ConfigValidator
from domain.errors import ValidationError
from domain.terminal import endpoint
from domain.values import FixedLine


def team(**meta):
    return {"meta": {"project": "sample", "lead": ["lead"], **meta}, "levels": ["work"],
            "kinds": {"look": {"level": "work", "helper": "none"}}, "members": {}}


class Selection(unittest.TestCase):
    def test_default_and_explicit_tmux_preserve_endpoint(self):
        options = (({}, None), ({"tmux": "private"}, "private"), ({"tmux": "/example/own"}, "/example/own"),
                   ({"terminal": {"adapter": "tmux"}}, None),
                   ({"terminal": {"adapter": "tmux", "socket": "private"}}, "private"))
        with patch.dict(sys.modules, {"agents.zellij": None}):
            for meta, socket in options:
                with self.subTest(meta=meta):
                    cfg = team(**meta)
                    self.assertEqual(ConfigValidator.validate(cfg), [])
                    self.assertEqual(endpoint(cfg), socket)
                    driver = terminal.backend(cfg)
                    self.assertIsInstance(driver, Tmux)
                    self.assertEqual(driver.socket, socket)

    def test_rejects_invalid_terminal_selection_before_constructing_a_driver(self):
        options = ({"terminal": None}, {"terminal": []}, {"terminal": {}},
                   {"terminal": {"adapter": "other"}}, {"terminal": {"adapter": []}},
                   {"terminal": {"adapter": "zellij"}}, {"terminal": {"adapter": "zellij", "socket": "own"}},
                   {"terminal": {"adapter": "zellij", "session": "sample", "extra": "option"}},
                   {"terminal": {"adapter": "tmux", "session": "sample"}},
                   {"terminal": {"adapter": "tmux", "socket": None}},
                   {"terminal": {"adapter": "tmux", "socket": "bad\0socket"}},
                   {"terminal": {"adapter": "tmux", "socket": "zellij:sample"}},
                   {"terminal": {"adapter": "tmux"}, "tmux": "private"}, {"tmux": "zellij:sample"},
                   {"terminal": {"adapter": "zellij", "session": "sample"}, "tmux": None})
        unsafe = (None, 7, "", "--help", "room with spaces", "room/name", "room\nname", "x" * 41)
        options += tuple({"terminal": {"adapter": "zellij", "session": session}} for session in unsafe)
        configs = [team(**meta) for meta in options] + [{**team(), "meta": []}]
        for cfg in configs:
            with self.subTest(meta=cfg["meta"]):
                self.assertTrue(ConfigValidator.validate(cfg))
                for choose in (endpoint, terminal.backend):
                    with self.assertRaises(ValidationError):
                        choose(cfg)

    def test_zellij_driver_and_pane_identity(self):
        cfg = team(terminal={"adapter": "zellij", "session": "sample.work-1"})
        self.assertEqual(ConfigValidator.validate(cfg), [])
        self.assertEqual(endpoint(cfg), "zellij:sample.work-1")
        self.assertNotEqual(endpoint(cfg), endpoint(team(tmux="sample.work-1")))
        row = {"session_name": "sample.work-1", "window_index": "1", "window_name": "work room",
               "pane_id": "%7", "pane_dead": "0"}
        driver = Mock()
        driver.panes.return_value = [row]
        factory = Mock(return_value=driver)
        with patch.dict(sys.modules, {"agents.zellij": SimpleNamespace(Zellij=factory)}):
            self.assertIs(terminal.backend(cfg), driver)
            factory.assert_called_once_with("sample.work-1")
            self.assertEqual(terminal.location(cfg, "%7"), "sample.work-1:1 work room %7")
            with patch.dict(os.environ, ZELLIJ_SESSION_NAME="other", ZELLIJ_PANE_ID="7"):
                self.assertIsNone(terminal.current_pane(cfg))
            with patch.dict(os.environ, ZELLIJ_SESSION_NAME="sample.work-1", ZELLIJ_PANE_ID="7"):
                self.assertEqual(terminal.current_pane(cfg), "%7")
                row["pane_dead"] = "1"
                self.assertIsNone(terminal.current_pane(cfg))
                self.assertIsNone(terminal.location(cfg, "%7"))

    def test_tmux_refuses_untrusted_keys_without_running_a_command(self):
        driver = Tmux()
        forged = str.__new__(FixedLine, "ordinary text")
        fields = {"pane_pid": "123"}
        with patch.object(driver, "_run") as run:
            for key in ("/clear", "Enter", "End", "C-c", forged, 0, []):
                with self.subTest(key=key):
                    self.assertFalse(driver.send("%7", key, fields))
            for changed in ({}, {"cursor_x": 0}, {"pane_id": "%9"}, {"pane_dead": "1"}, {"pane_in_mode": "1"}):
                with self.subTest(fields=changed):
                    self.assertFalse(driver.send("%7", None, changed))
            self.assertFalse(driver.send("name", None, fields))
            run.assert_not_called()

    def test_control_keys_use_the_same_pane_guard(self):
        driver = Tmux()
        with patch.object(driver, "_run", return_value="sent\n") as run:
            for key in ("0", "C-o"):
                with self.subTest(key=key):
                    self.assertTrue(driver.send("%7", key, {"cursor_x": "2"}))
                    args = run.call_args.args
                    self.assertEqual(args[:4], ("if-shell", "-F", "-t", "%7"))
                    self.assertIn("#{==:#{cursor_x},2}", args[4])
                    self.assertIn(f"send-keys -t %7 {key};", args[5])


@unittest.skipUnless(shutil.which("tmux"), "tmux is unavailable")
class PrivateTmux(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.socket = os.path.join(folder.name, "own")
        self.cfg = team(terminal={"adapter": "tmux", "socket": self.socket})
        self.driver = terminal.backend(self.cfg)
        self.run_tmux("-f", "/dev/null", "new-session", "-ds", "room", "-n", "first room", "-x", "120", "cat")
        self.addCleanup(self.run_tmux, "kill-server")
        self.pane = self.driver.panes()[0]["pane_id"]

    def run_tmux(self, *args):
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        result = subprocess.run(["tmux", "-S", self.socket, *args], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.rstrip("\n")

    def test_pane_metadata_capture_and_focus_are_scoped_to_the_caller_session(self):
        self.assertEqual(terminal.location(self.cfg, self.pane), f"room:0 first room {self.pane}")
        self.assertIsNone(terminal.location(self.cfg, "%9999"))
        here = self.driver.panes()[0]
        self.assertEqual(set(here), set("pid start_time session_id session_name window_id window_index window_name "
                                       "window_active pane_id pane_pid pane_tty pane_dead pane_active pane_current_command "
                                       "pane_in_mode pane_width pane_height cursor_x cursor_y history_size".split()))
        self.assertTrue(all(isinstance(value, str) for value in here.values()))
        self.assertEqual(self.driver.server(), [here["pid"], here["start_time"]])
        self.assertRegex(here["session_id"], r"^\$[0-9]+$")
        self.assertRegex(here["window_id"], r"^@[0-9]+$")
        self.assertRegex(self.pane, r"^%[0-9]+$")
        self.assertIsNotNone(self.driver.capture(self.pane, styled=True))
        self.assertIsNone(self.driver.capture("%9999"))
        window = self.run_tmux("new-window", "-dP", "-F", "#{window_id}", "-t", "room", "cat")
        pane = self.run_tmux("split-window", "-dP", "-F", "#{pane_id}", "-t", window, "cat")
        other = self.run_tmux("new-session", "-dPs", "other", "-F", "#{pane_id}", "cat")
        with patch.dict(os.environ, TMUX=f"{self.socket},0,{here['session_id'][1:]}", TMUX_PANE=self.pane):
            self.assertIsNone(terminal.current_pane(self.cfg))
            self.assertFalse(self.driver.focus(pane))
        with patch.dict(os.environ, TMUX=f"{self.socket},{here['pid']},{here['session_id'][1:]}", TMUX_PANE=self.pane):
            self.assertEqual(terminal.current_pane(self.cfg), self.pane)
            self.assertFalse(self.driver.focus(other))
            self.assertTrue(self.driver.focus(pane))
        changed = next(row for row in self.driver.panes() if row["pane_id"] == pane)
        self.assertEqual((changed["window_active"], changed["pane_active"]), ("1", "1"))

    def test_tmux_rechecks_fields_at_paste_and_enter(self):
        line = FixedLine("next", "member", program="/example/eng.py", folder="/example/team").labelled("sample")
        before = self.driver.panes()[0]
        fields = {key: before[key] for key in ("pid", "start_time", "pane_pid", "cursor_x")}
        self.assertFalse(self.driver.send(self.pane, line, {**fields, "cursor_x": "999"}))
        self.assertTrue(self.driver.send(self.pane, line, fields))
        self.wait_for(lambda: self.driver.capture(self.pane).count(line) == 1)
        self.assertFalse(self.driver.send(self.pane, None, fields))
        fields["cursor_x"] = self.driver.panes()[0]["cursor_x"]
        self.assertTrue(self.driver.send(self.pane, None, fields))
        self.wait_for(lambda: self.driver.capture(self.pane).count(line) == 2)

    def test_trusted_launch_uses_the_shell_field_checks(self):
        folder = os.path.dirname(self.socket)
        line = LaunchLine(self.cfg, LOOP, folder, loop_command(folder, False))
        expected = dict(zip(FIELDS, self.run_tmux("display-message", "-pt", self.pane, FRAME).split()))
        self.assertFalse(self.driver.send(self.pane, line, {"pane_id": self.pane}))
        self.assertFalse(self.driver.send(self.pane, line, {**expected, "pane_pid": "0"}))
        self.assertTrue(self.driver.send(self.pane, line, dict(reversed(tuple(expected.items())))))
        self.wait_for(lambda: line in self.run_tmux("capture-pane", "-pJ", "-t", self.pane))

    def wait_for(self, check):
        deadline = time.monotonic() + 3
        while not check():
            self.assertLess(time.monotonic(), deadline, "expected output did not appear")
            time.sleep(0.02)
