"""Run Codex delivery against an isolated Zellij-shaped terminal."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))

from agents import codex_input, terminal, terminal_codex
from cli import codex_input as cli
from domain.values import FixedLine
from store import state


IDLE = ("  >_ OpenAI Codex (v0.1.0)\n\n• Previous answer\n\n› Ask Codex to do anything\n\n"
        "  gpt-0.1-sample high · Context 37% left\n  ? for shortcuts\n")
APPROVAL = "Would you like to run the following command?\n› 1. Yes, proceed\n  2. No, cancel\n"


class Pane:
    def __init__(self):
        self.row = dict(pid="10", start_time="20", pane_id="%7", pane_pid="30", pane_tty="/dev/sample",
                        pane_dead="0", pane_in_mode="", pane_active="1", pane_current_command="codex",
                        session_id="$10", session_name="example", window_id="@2", cursor_y="4", cursor_x="2",
                        pane_width="240", pane_height="24")
        self.screen = IDLE
        self.keys = []
        self.after_paste = "temporary text\n"
        self.before_action = lambda line: None

    def panes(self):
        return [dict(self.row)]

    def capture(self, pane, styled=False):
        if pane != self.row["pane_id"]:
            return None
        if styled:
            return self.screen.replace("› Ask Codex to do anything", "› \x1b[2mAsk Codex to do anything  \x1b[0m")
        return self.screen

    def _action(self, pane, line, fields):
        self.keys.append((pane, line, fields))
        if line is None:
            self.screen = IDLE
            self.row.update(cursor_x="2", cursor_y="4")
        else:
            self.screen = self.after_paste
            self.row.update(cursor_x="", cursor_y="")

    def send(self, pane, line, fields):
        if pane != self.row["pane_id"] or any(self.row.get(name) != value for name, value in fields.items()):
            return False
        self.before_action(line)
        self._action(pane, line, fields)
        return True


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.cfg = {"meta": {"project": "example", "lead": ["owner"],
                             "terminal": {"adapter": "zellij", "session": "example"}},
                    "levels": ["low"], "kinds": {"look": {"level": "low", "helper": "owner"}},
                    "members": {"member": {"name": "member", "group": "sample", "levels": ["low"]}}}
        (self.folder / "team.json").write_text(json.dumps(self.cfg))
        with sqlite3.connect(self.folder / "eng.db") as db:
            state.create(db)
            state.value(db, "tmux", ["10", "20"])
        self.driver = Pane()
        self.line = FixedLine("next", "member", program=cli._PROGRAM, folder=str(self.folder))
        self.delivery = cli.Delivery(str(self.folder), "member", False, None, time.monotonic() + 9)
        deps = ExitStack()
        self.addCleanup(deps.close)
        self.backend = deps.enter_context(patch.object(terminal, "backend", side_effect=lambda cfg: self.driver))
        self.queue = deps.enter_context(patch.object(cli.codex_queue, "deliver", return_value=False))
        deps.enter_context(patch.object(codex_input, "process_table", return_value={}))
        self.foreground = deps.enter_context(patch.object(codex_input, "foreground", return_value=(31, (31, 30))))
        self.markers = deps.enter_context(patch.object(codex_input, "member_markers", return_value={"member"}))
        deps.enter_context(patch.object(cli, "process_started", side_effect=lambda pid: [pid, 1]))
        deps.enter_context(patch.object(self.delivery, "run", side_effect=AssertionError("unexpected raw command")))

    def invoke(self, sleep=None, raw=None):
        waited = Mock(side_effect=sleep)
        argv = ["codex_input.py", "--dir", str(self.folder), "--from", self.delivery.who]
        if self.delivery.lead:
            argv.append("--lead")
        with patch.object(sys, "argv", argv), patch.object(cli, "Delivery", return_value=self.delivery), \
                patch.object(cli, "_LOCK_DIR", self.folder / "locks"), patch.object(cli.time, "sleep", waited), \
                patch.object(cli, "_stdin", return_value=str(self.line) if raw is None else raw), \
                patch.dict(os.environ, TMUX="foreign,1,0", ZELLIJ_SESSION_NAME="other"), \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            result = cli.main()
        return result, out.getvalue(), waited

    def test_one_settled_enter_ignores_echo_but_keeps_the_identity_guard(self):
        def settle(seconds):
            self.assertEqual(seconds, cli._PASTE_SETTLE)
            self.assertEqual([key[1] for key in self.driver.keys], [self.line.labelled("example")])

        code, output, waited = self.invoke(settle)
        self.assertEqual((code, output), (0, "typed\n"))
        waited.assert_called_once_with(cli._PASTE_SETTLE)
        paste, enter = self.driver.keys
        self.assertEqual((paste[0], enter[0], enter[1]), ("%7", "%7", None))
        self.assertIsInstance(paste[1], FixedLine)
        self.assertEqual(paste[2]["cursor_x"], "2")
        self.assertNotIn("cursor_x", enter[2])
        self.assertNotIn("pane_in_mode", enter[2])
        self.assertEqual({k: enter[2][k] for k in ("pid", "start_time", "window_id", "pane_pid")},
                         {"pid": "10", "start_time": "20", "window_id": "@2", "pane_pid": "30"})
        self.foreground.assert_called_with(30, "sample", {})
        self.assertTrue(all(call.args[0]["meta"]["terminal"]["session"] == "example" for call in self.backend.call_args_list))

    def test_configured_lead_uses_the_same_settled_delivery(self):
        self.cfg["meta"].update(lead_panes={"owner": "%7"}, lead_agents={"owner": "codex"})
        (self.folder / "team.json").write_text(json.dumps(self.cfg))
        self.delivery.who, self.delivery.lead = "owner", True
        self.line = FixedLine("compact", "owner")
        self.markers.return_value = set()
        code, output, waited = self.invoke()
        self.assertEqual((code, output), (0, "typed\n"))
        self.assertEqual([key[1] for key in self.driver.keys], [self.line, None])
        waited.assert_called_once_with(cli._PASTE_SETTLE)

    def test_approval_appearing_after_the_literal_refuses_enter(self):
        self.driver.after_paste = APPROVAL
        code, output, _ = self.invoke()
        self.assertEqual(code, 5)
        self.assertIn("approval dialog is open", output)
        self.assertEqual([key[1] for key in self.driver.keys], [self.line.labelled("example")])

    def test_a_pane_moving_to_another_tab_refuses_enter(self):
        code, output, _ = self.invoke(lambda _: self.driver.row.update(window_id="@9"))
        self.assertEqual(code, 5)
        self.assertIn("before Enter", output)
        self.assertEqual(len(self.driver.keys), 1)

    def test_config_change_during_paste_does_not_contact_the_other_backend(self):
        self.delivery.run.side_effect = OSError("unexpected raw command")

        def change(_):
            self.cfg["meta"]["terminal"] = {"adapter": "tmux", "socket": "other"}
            (self.folder / "team.json").write_text(json.dumps(self.cfg))

        code, output, _ = self.invoke(change)
        self.assertEqual(code, 5)
        self.assertIn("configured terminal changed (before Enter)", output)
        self.delivery.run.assert_not_called()
        self.assertEqual(len(self.driver.keys), 1)

    def test_mismatched_saved_pin_or_session_refuses_without_tmux_fallback(self):
        self.driver.row["start_time"] = "21"
        code, output, _ = self.invoke()
        self.assertNotEqual(code, 0)
        self.assertIn("does not match its pin", output)
        self.driver.row.update(start_time="20", session_name="other")
        code, output, _ = self.invoke()
        self.assertNotEqual(code, 0)
        self.assertIn("Zellij session does not match", output)
        self.delivery.run.assert_not_called()
        self.assertEqual(self.driver.keys, [])

    def test_deadline_is_checked_at_the_native_write(self):
        def expire(line):
            if line is None:
                self.delivery.deadline = time.monotonic() - 1

        self.driver.before_action = expire
        code, output, _ = self.invoke()
        self.assertEqual(code, 5)
        self.assertIn("timed out", output)
        self.assertEqual(len(self.driver.keys), 1)

    def test_fixed_stdin_and_process_markers_still_gate_the_alternate_backend(self):
        code, _, _ = self.invoke(raw="plain text")
        self.assertEqual(code, 6)
        self.backend.assert_not_called()
        self.markers.return_value = {"other"}
        code, output, _ = self.invoke()
        self.assertNotEqual(code, 0)
        self.assertIn("no unique foreground Codex environment placement", output)
        self.assertEqual(self.driver.keys, [])

    def test_queue_precedes_terminal_input_on_zellij(self):
        self.queue.return_value = True
        code, output, waited = self.invoke()
        self.assertEqual((code, output), (0, "queued\n"))
        waited.assert_not_called()
        self.assertEqual(self.driver.keys, [])

    def test_styled_placeholder_is_bound_to_the_plain_capture(self):
        transport = terminal_codex.connect(self.cfg, self.delivery.run, self.delivery.remaining)
        fields = transport.panes(["10", "20"])["%7"]
        _, screen = transport.screen(fields, 4, True)
        self.assertTrue(screen.endswith("› \x1b[2mAsk Codex to do anything\x1b[0m\n"))
        capture = self.driver.capture
        self.driver.capture = lambda pane, styled=False: capture(pane, styled).replace("anything", "else") if styled else capture(pane)
        with self.assertRaisesRegex(cli.Refused, "styled composer row changed"):
            transport.screen(fields, 4, True)
