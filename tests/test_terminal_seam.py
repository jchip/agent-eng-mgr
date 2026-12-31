"""The manager delegates terminal operations without naming a driver or sending raw commands."""
import ast
import os
import time
import unittest
from unittest.mock import patch

from test_terminal_boundary import ROOT, concrete
from test_eng import eng
from agents import terminal_codex, terminal_observe
from cli import codex_input
from store import state
import loop
import type_line
import window


CALLERS = ("loop.py", "lead_wake.py", "team_launch.py", "type_line.py", "cli/codex_input.py", "window.py")
COMMANDS = {"list-panes", "list-tabs", "capture-pane", "dump-screen", "display-message",
            "send-keys", "write-chars", "focus-pane-id", "select-pane", "new-window", "new-tab"}


def violations(source):
    bad = concrete(source)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name in ("tmux", "zellij"):
            bad.append(node.lineno)
        if isinstance(node, ast.Attribute) and node.attr in ("tmux", "zellij", "read_tmux_pin"):
            bad.append(node.lineno)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in COMMANDS:
            bad.append(node.lineno)
    return bad


class Seam(unittest.TestCase):
    def test_manager_only_uses_terminal_interfaces(self):
        for name in CALLERS:
            with self.subTest(name=name):
                self.assertEqual(violations((ROOT / name).read_text()), [])

    def test_architecture_check_detects_concrete_calls_and_environment(self):
        for source in ("window.tmux(cfg)", "send(window.tmux)", "window.run(cfg, 'list-panes')",
                       "os.getenv('TMUX_PANE')", "os.environ['ZELLIJ_SESSION_NAME']", "value(db, 'tmux')",
                       "from store.db import read_tmux_pin", "from agents.zellij import Zellij"):
            with self.subTest(source=source):
                self.assertTrue(violations(source))

    def test_legacy_injection_is_resolved_when_the_operation_runs(self):
        cfg = {"meta": {}}
        ops = window.operations(cfg)
        with patch.object(window, "tmux", return_value="10 20 %3 0\n") as runner:
            self.assertEqual(loop.live_lead_panes(cfg, ["10", "20"]), {"%3"})
            runner.return_value = "10 20\n"
            self.assertEqual(ops.server(), ["10", "20"])
            self.assertEqual(runner.call_count, 2)

    def test_explicit_alternate_terminal_never_runs_legacy_commands(self):
        cfg = {"meta": {"terminal": {"adapter": "zellij", "session": "example"}}}
        with patch.object(window, "tmux", side_effect=AssertionError("unexpected legacy command")), \
                patch.object(terminal_observe, "backend") as backend:
            backend.return_value.panes.return_value = [dict(pid="10", start_time="20", pane_id="%3", pane_dead="0")]
            self.assertEqual(loop.live_lead_panes(cfg, ["10", "20"]), {"%3"})

    def test_sender_drops_inherited_target_and_preserves_external_settings(self):
        env = dict(TMUX="foreign,1,0", TMUX_PANE="%9", TMUX_TMPDIR="private", CODEX_HOME="example")
        with patch.dict(os.environ, env, clear=True):
            delivery = codex_input.Delivery("folder", "member", False, None, time.monotonic() + 1)
            self.assertEqual(delivery.env, {"TMUX_TMPDIR": "private", "CODEX_HOME": "example"})
            self.assertEqual(dict(os.environ), env)

    def test_delivery_target_preserves_legacy_arguments(self):
        driver = terminal_codex.TmuxCodex("example", self.fail)
        target = codex_input.Target(driver, (), (), ())
        self.assertEqual(target.tmux, driver.arguments)
        self.assertIs(loop.remember_server, loop.remember_tmux)

    def test_input_uses_the_shared_pin_key(self):
        with patch.object(eng, "data") as data, patch.object(loop, "value", return_value=["10", "20"]) as get:
            self.assertEqual(type_line.server_pin(), ["10", "20"])
            get.assert_called_once_with(data.return_value.__enter__.return_value, state.SERVER_PIN)
