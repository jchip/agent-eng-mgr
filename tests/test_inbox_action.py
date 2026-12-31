"""Focused tests for ActionKind.INBOX across Claude Code, Codex, and agy sender paths."""
import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_eng import Case, eng
import eng as eng_mod
import type_line
from agents import claude_socket, codex_queue, guard, lead_input, session_delivery
from cli import codex_input
from domain.values import ActionKind, FixedLine


class InboxAction(Case):
    def setUp(self):
        super().setUp()
        self.program = os.path.abspath(eng_mod.__file__)
        self.folder = eng_mod.folder()
        self.member_line = FixedLine(ActionKind.INBOX, "ada", program=self.program, folder=self.folder)
        self.lead_line = FixedLine(ActionKind.INBOX, "lead", program=self.program, folder=self.folder)

    def test_fixed_line_and_rejects_open_text(self):
        self.assertEqual(ActionKind.INBOX.value, "inbox")
        self.assertEqual(self.member_line, f"Run: python3 {self.program} inbox --dir {self.folder} --from ada")
        self.assertTrue(FixedLine.is_fixed(self.member_line))
        self.assertTrue(FixedLine.is_fixed(self.lead_line))
        self.assertTrue(FixedLine.is_fixed(FixedLine.unlabelled(self.member_line.labelled("example"))))

        for bad in (
            f"Run: python3 {self.program} inbox --dir {self.team} --from ada extra",
            f"Run: python3 {self.program} chat inbox --dir {self.team} --from ada",
            "hello world",
            "/inbox",
        ):
            self.assertFalse(FixedLine.is_fixed(bad), bad)

    def test_codex_and_agy_fixed_line_gates_accept_lead_and_member_inbox(self):
        self.assertEqual(codex_input.fixed_line(self.member_line, self.folder, "ada", False), self.member_line)
        self.assertEqual(codex_input.fixed_line(self.lead_line, self.folder, "lead", True), self.lead_line)
        with self.assertRaises(codex_input.Refused):
            codex_input.fixed_line("open text", self.folder, "ada", False)

        member_args = SimpleNamespace(lead=False, who="ada")
        lead_args = SimpleNamespace(lead=True, who="lead")
        with patch("sys.stdin", io.StringIO(self.member_line + "\n")):
            self.assertEqual(type_line.fixed_line(member_args, {"agent": "agy"}), self.member_line)
        with patch("sys.stdin", io.StringIO(self.lead_line + "\n")):
            self.assertEqual(type_line.fixed_line(lead_args, {"agent": "agy"}), self.lead_line)
        with patch("sys.stdin", io.StringIO("open text\n")):
            self.assertIsNone(type_line.fixed_line(member_args, {"agent": "agy"}))

    def test_claude_codex_queue_and_guard_synthetic_paths(self):
        # Claude session_delivery / socket path
        self.assertIsNotNone(session_delivery._channel("claude", self.member_line))
        self.assertIsNone(session_delivery._channel("claude", str(self.member_line)))
        with self.assertRaises(TypeError):
            claude_socket.send("/nonexistent", str(self.member_line), lambda: True, "example")

        # Codex queue path rejects plain string, accepts FixedLine(INBOX)
        with self.assertRaises(TypeError):
            codex_queue.deliver(None, None, None, None, str(self.member_line))
        self.assertFalse(codex_queue.deliver(
            None, None, SimpleNamespace(fresh=lambda: True), None, self.member_line,
        ))

        # Lead input rejects plain string
        with self.assertRaises(TypeError):
            lead_input.send("codex", str(self.member_line), "lead", "inbox", 10, None, self.folder)

        # Guard synthetic send path accepts FixedLine(INBOX) and rejects plain str
        sent_tmux = []
        def fake_run(*args):
            sent_tmux.append(args)
            return "sent\n"

        self.assertTrue(guard.InputLineGuard.send_if("%1", self.member_line, [("pane_id", "%1")], fake_run))
        with self.assertRaises(TypeError):
            guard.InputLineGuard.send_if("%1", str(self.member_line), [("pane_id", "%1")], fake_run)
