"""Local connector snapshots, terminal navigation and a private jump target."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from test_window import TmuxCase
from agents import claude_probe, remote_display
from agents.remote_connector import Connector
from agents.remote_session import write
from cli.remote_dashboard import Screen
from views.dashboard_layout import plain


class Display(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.path = self.root / remote_display.FILE

    def test_the_snapshot_filters_local_state_and_never_sends_it_on_the_wire(self):
        display = remote_display.Snapshot({"host": "sample.example", "team": "Sample team"}, lambda data: write(self.path, data))
        agents = ("claude", "codex", "agy")
        drivers = {
            name: SimpleNamespace(actions=(), pid=10, adapter=SimpleNamespace(profile=SimpleNamespace(name=name)),
                                  look=lambda: dict(state="idle", session="private-session", model="sample-model",
                                                    effort="high", used=1234, percent=80, transcript="private-text",
                                                    token="private-token"))
            for name in agents
        }
        connector = Connector(self.root / "journal.json", drivers, dashboard=display)
        self.addCleanup(connector.close)
        sent = []
        connector.connect(sent.append)
        frame = self.path.read_text()
        for hidden in ("private-session", "private-text", "private-token"):
            self.assertNotIn(hidden, frame)
            self.assertNotIn(hidden, str(sent))
        self.assertNotIn("high", str(sent))
        self.assertNotIn("percent", str(sent))
        self.assertEqual(set(remote_display.read(self.root)["members"]), set(agents))
        connector._note("codex", "a" * 32, 1, "uncertain", "private-protocol")
        token = next(token for token, who in connector.workers.items() if who == "codex")
        connector.ask(token, "inbox", {})
        connector.beat()
        screen = Screen(self.root, False)
        text = plain(screen.lines(100, 15))
        for shown in ("Sample team", "sample.example", "sample-model high", "1,234 tokens", "80% left", "uncertain", "request pending"):
            self.assertIn(shown, text)
        self.assertNotIn("private-protocol", self.path.read_text())

    def test_selection_survives_refresh_and_unavailable_jump_only_updates_the_hint(self):
        members = {who: dict(assistant=who, state="idle", pid=10) for who in ("agy", "codex")}
        data = dict(version=1, updated=time.time() - 50, contact=time.time() - 80, state="connected", members=members)
        write(self.path, data)
        screen = Screen(self.root, True)
        with patch.object(remote_display, "target") as target:
            text = plain(screen.lines(80, 15))
            self.assertIn("snapshot stale", text)
            self.assertIn("central contact 1m ago", text)
            self.assertNotIn("Enter jump", text)
            self.assertFalse(screen.keys(b"\x1b[B"))
            self.assertEqual(screen.selected, "codex")
            members["claude"] = dict(assistant="claude", state="busy", pid=20)
            write(self.path, data)
            screen.lines(80, 15)
            self.assertEqual(screen.selected, "codex")
            self.assertFalse(screen.keys(b"\rx"))
            self.assertEqual(screen.hint, "Jump unavailable")
            self.assertTrue(screen.keys(b"q"))
            target.assert_not_called()

    def test_an_unknown_version_or_symlink_is_not_read(self):
        write(self.path, {"version": 999})
        self.assertEqual(remote_display.read(self.root), {})
        self.path.unlink()
        file = self.root / "other"
        write(file, {"version": 1, "team": "sample"})
        self.path.symlink_to(file)
        self.assertEqual(remote_display.read(self.root), {})


class Jump(TmuxCase):
    def test_the_local_adapter_proves_the_viewer_target_and_process(self):
        current = self.tmux("display-message", "-p", "#{pane_id}")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "cat")
        pid, server, start, session = self.tmux(
            "display-message", "-p", "-t", pane, "#{pane_pid} #{pid} #{start_time} #{session_id}").split()
        root = Path(self.dir)
        (root / "members.json").write_text(json.dumps({"member": dict(
            pid=int(pid), pane=pane, terminal=dict(adapter="tmux", socket=self.server.socket))}))
        member = dict(assistant="codex", state="idle", pane=pane, pid=int(pid), terminal="tmux",
                      pin=[server, start], birth=claude_probe.process_started(int(pid)))
        path = root / remote_display.FILE
        data = dict(version=1, updated=time.time(), members={"member": member})
        write(path, data)
        screen = Screen(root, True)
        with patch.dict(os.environ, TMUX=f"{self.server.socket},{server},{session[1:]}", TMUX_PANE=current):
            self.assertIn("Enter jump", plain(screen.lines(80, 15)))
            member["pin"] = [server, "0"]
            write(path, data)
            self.assertFalse(screen.keys(b"\r"))
            self.assertEqual(screen.hint, "Jump unavailable")
            self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}"), current)
            member["pin"] = [server, start]
            write(path, data)
            self.assertFalse(screen.keys(b"\r"))
            self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}"), pane)
