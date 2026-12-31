"""The CLI knows its caller only through the team's terminal."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))

from agents import terminal
from cli import dispatch
from domain.errors import No, ValidationError

TERMINAL_ENV = ("TMUX", "TMUX_PANE", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID")
ZELLIJ = {"ZELLIJ_SESSION_NAME": "sample", "ZELLIJ_PANE_ID": "7"}


class Caller(unittest.TestCase):
    def setUp(self):
        scope = patch.dict(os.environ)
        scope.start()
        self.addCleanup(scope.stop)
        for key in TERMINAL_ENV:
            os.environ.pop(key, None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        Path(self.folder, "team.json").write_text("{}")

    def bindings(self, **meta):
        cfg = {"meta": {"lead_panes": {"lead": "%8"}, **meta}, "members": {"ada": {"pane": "%7"}}}
        return SimpleNamespace(folder=lambda: self.folder, team=Mock(return_value=cfg),
                               placed=Mock(side_effect=lambda value: value), whose=Mock())

    def refused(self, b):
        with self.assertRaisesRegex(No, "who are you"):
            dispatch.me(b, None)

    def test_asks_the_adapter_with_the_team_settings(self):
        b = self.bindings()
        for pane, who in (("%7", "ada"), ("%8", "lead")):
            with patch.object(terminal, "current_pane", return_value=pane) as ask:
                self.assertEqual(dispatch.me(b, None), who)
            ask.assert_called_once_with(b.team.return_value)

    def test_no_pane_places_nobody(self):
        b = self.bindings()
        self.refused(b)
        b.placed.assert_not_called()

    def test_no_team_still_asks_for_a_name(self):
        os.remove(Path(self.folder, "team.json"))
        b = self.bindings()
        os.environ["TMUX_PANE"] = "%7"
        self.refused(b)
        b.team.assert_not_called()

    def test_a_given_name_needs_no_terminal(self):
        b = self.bindings()
        b.whose.return_value = "ada"
        with patch.object(terminal, "current_pane") as ask:
            self.assertEqual(dispatch.me(b, "ada"), "ada")
        ask.assert_not_called()

    def test_a_pane_number_alone_still_names_a_tmux_caller(self):
        os.environ["TMUX_PANE"] = "%7"
        self.assertEqual(dispatch.me(self.bindings(), None), "ada")
        os.environ["TMUX_PANE"] = "seven"
        self.assertIsNone(terminal.current_pane({"meta": {}}))

    def test_never_falls_back_to_another_terminal(self):
        zellij = self.bindings(terminal={"adapter": "zellij", "session": "sample"})
        os.environ["TMUX_PANE"] = "%7"
        with patch.dict(sys.modules, {"agents.zellij": None}):
            self.refused(zellij)
        os.environ.pop("TMUX_PANE")
        os.environ.update(ZELLIJ)
        with patch.dict(sys.modules, {"agents.zellij": None}):
            self.refused(self.bindings())

    def test_zellij_caller_must_be_a_live_pane(self):
        row = {"pane_id": "%7", "pane_dead": "0", "session_name": "sample"}
        driver = Mock()
        driver.panes.return_value = [row]
        os.environ.update(ZELLIJ)
        b = self.bindings(terminal={"adapter": "zellij", "session": "sample"})
        with patch.dict(sys.modules, {"agents.zellij": SimpleNamespace(Zellij=Mock(return_value=driver))}):
            self.assertEqual(dispatch.me(b, None), "ada")
            row["pane_dead"] = "1"
            self.refused(b)

    def test_the_adapter_refuses_bad_settings(self):
        os.environ["TMUX_PANE"] = "%7"
        with self.assertRaises(ValidationError):
            dispatch.me(self.bindings(terminal={"adapter": "other"}), None)


@unittest.skipUnless(shutil.which("tmux"), "tmux is unavailable")
class PrivateTmuxCaller(unittest.TestCase):
    def test_a_pane_of_another_server_is_nobody(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        socket = os.path.join(folder.name, "own")
        env = {k: v for k, v in os.environ.items() if k not in TERMINAL_ENV}

        def tmux(*args):
            return subprocess.run(["tmux", "-S", socket, *args], env=env, capture_output=True,
                                  text=True, timeout=5, check=True).stdout.strip()

        tmux("-f", "/dev/null", "new-session", "-d", "cat")
        self.addCleanup(tmux, "kill-server")
        pid, session, pane = tmux("display-message", "-p", "#{pid} #{session_id} #{pane_id}").split()
        cfg = {"meta": {"tmux": socket}, "members": {"ada": {"pane": pane}}}
        Path(folder.name, "team.json").write_text("{}")
        b = SimpleNamespace(folder=lambda: folder.name, team=lambda: cfg, placed=lambda value: value)
        with patch.dict(os.environ, TMUX=f"{socket},{pid},{session[1:]}", TMUX_PANE=pane):
            self.assertEqual(dispatch.me(b, None), "ada")
        with patch.dict(os.environ, TMUX=f"{socket},0,{session[1:]}", TMUX_PANE=pane):
            with self.assertRaisesRegex(No, "who are you"):
                dispatch.me(b, None)


if __name__ == "__main__":
    unittest.main()
