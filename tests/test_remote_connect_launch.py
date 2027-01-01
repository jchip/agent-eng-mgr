"""remote-connect --launch prepares the connector folder once, before it binds members."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_eng import eng      # puts the package on the path
from agents import remote_launch, remote_session, remote_ssh
from cli import remote
from domain.errors import No


class Quiet:
    """A connection that ends at once."""
    def send(self, message):
        pass

    def read(self, wait):
        return None


class ConnectLaunch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        os.chmod(self.root, 0o700)
        self.calls = []
        for target, name, new in (
            (remote_ssh, "settings", lambda root: self.note("settings") or dict(team="t", connector="c", host="central.example")),
            (remote_ssh, "dial", self.transport),
            (remote_session, "bound", lambda root, pane_session: self.note("bound") or {}),
            (remote_launch, "prepare", lambda root: self.note(("prepare", root))),
        ):
            p = patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def note(self, what):
        self.calls.append(what)

    def transport(self, cfg, talk, wait):
        for _ in range(3):      # reconnects
            self.note("connect")
            talk(Quiet())

    def test_without_the_flag_nothing_is_started(self):
        remote.dial(str(self.root))
        self.assertEqual(self.calls, ["settings", "bound", "connect", "connect", "connect"])

    def test_launch_runs_once_before_members_are_read(self):
        remote.dial(str(self.root), True)
        self.assertEqual(self.calls, ["settings", ("prepare", self.root), "bound", "connect", "connect", "connect"])

    def test_a_refused_launch_connects_nothing(self):
        with patch.object(remote_launch, "prepare", side_effect=No("refused")), self.assertRaisesRegex(No, "refused"):
            remote.dial(str(self.root), True)
        self.assertEqual(self.calls, ["settings"])

    def test_ctrl_c_during_the_launch_ends_quietly(self):
        with patch.object(remote_launch, "prepare", side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as ended:
            remote.dial(str(self.root), True)
        self.assertEqual(ended.exception.code, 130)

    def test_the_flag_is_parsed_and_passed_on(self):
        for extra, wanted in (([], False), (["--launch"], True)):
            with patch.object(remote, "dial", return_value=None) as dial:
                eng.main(["remote-connect", str(self.root), *extra])
            dial.assert_called_once_with(str(self.root), wanted)
