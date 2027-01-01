"""A real round delivers the command warning through the fixed member inbox wake."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

from test_eng import eng
from domain.values import ActionKind, FixedLine
import test_window
import loop


class CommandWarning(test_window.Windows):
    def inbox(self):
        out = io.StringIO()
        with redirect_stdout(out):
            eng.main(["inbox", "--dir", self.team, "--from", "ada", "--json"])
        return json.loads(out.getvalue())

    def shell(self, started):
        registration, = Path(self.dir, ".claude", "sessions").glob("*.json")
        row = json.loads(registration.read_text())
        row.update(status="shell", statusUpdatedAt=int(started * 1000))
        replacement = registration.with_suffix(".new")
        replacement.write_text(json.dumps(row))
        replacement.replace(registration)

    def test_overdue_command_delivers_one_fixed_wake_without_chat(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.live()
        wake = FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())
        started = time.time()
        self.shell(started)
        with patch("agents.claude_shell.background", return_value={"shell_pid": os.getpid(), "shell_started_at": started}):
            self.round()
            self.assertNotIn("command_warning", self.inbox())
            self.round(loop.STUCK + 1)
            self.assertEqual(self.got(), [wake])
            warning = self.inbox()["command_warning"]
            self.assertEqual(warning["task"], task)
            self.assertIn("without aem until", warning["text"])
            self.shell(started)
            self.round(90)
            self.assertEqual(Path(self.dir, "ada.got").read_text().splitlines(), [wake])
            self.assertNotEqual(self.inbox()["command_warning"]["text"], warning["text"])
        self.tmux("send-keys", "-t", self.pane(), "work", "Enter")
        self.got()
        self.round()
        self.assertNotIn("command_warning", self.inbox())
