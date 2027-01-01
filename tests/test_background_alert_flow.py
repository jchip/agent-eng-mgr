"""A lead DM arrives in the same round as a background command warning."""
import os
from pathlib import Path
import time
from unittest.mock import patch

import test_chat_cli_service
import test_member_command_warning
import test_window
from test_eng import eng
from domain.values import ActionKind, FixedLine


class BackgroundAlertFlow(test_window.Windows):
    cli = test_chat_cli_service.ChatServiceCLI.cli
    chat = test_chat_cli_service.ChatServiceCLI.chat
    shell = test_member_command_warning.CommandWarning.shell

    def test_one_wake_for_both_then_another_for_the_next_dm(self):
        self.settings(lambda cfg: cfg["limits"].update(shell_wait_minutes=10))
        self.later = -601  # Match the fake member's real transcript clock at the first wake.
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.live()
        wake = FixedLine(ActionKind.INBOX, "ada", program=eng.__file__, folder=eng.folder())
        started = time.time()
        self.shell(started)
        with patch("agents.claude_shell.background", return_value={"shell_pid": os.getpid(), "shell_started_at": started}):
            self.round()
            self.assertEqual(self.cli("inbox"), "inbox empty\n")
            first = self.chat("dm", "ada", "first message", who="lead")
            self.round(601)
            self.assertEqual(self.got(), [wake])
            inbox = self.cli("inbox")
            warning = f"System | Command warning (task {task})"
            self.assertIn(warning, inbox)
            self.assertIn("lead (lead): first message", inbox)

            self.shell(started)  # The fake member went idle after handling the line.
            self.chat("ack", first["id"], "--through", str(first["message_id"]))
            self.round()
            received = Path(self.dir, "ada.got")
            self.assertEqual(received.read_text().splitlines(), [wake])
            remaining = self.cli("inbox")
            self.assertIn(warning, remaining)
            self.assertNotIn("first message", remaining)
            self.round(610)
            aged = self.cli("inbox")
            self.assertIn(warning, aged)
            self.assertNotEqual(remaining, aged)
            self.assertEqual(received.read_text().splitlines(), [wake])

            self.chat("dm", "ada", "second message", who="lead")
            self.round()
            self.assertEqual(self.got(), [wake, wake])
            inbox = self.cli("inbox")
            self.assertIn(warning, inbox)
            self.assertIn("lead (lead): second message", inbox)
