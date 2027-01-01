"""Local lifecycle dispatch and stale target checks, with private terminal fixtures."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_eng import Case
from agents import embedded, member_lifecycle
from agents.remote_session import Session
from agents.terminal_launch import lifecycle
from agents.session_delivery import Changed
from agents.terminal_windows_zellij import ZellijWindows
from domain.errors import No
from domain.values import FixedLine
from engine import embedded_runtime
from private_tmux import PrivateTmux
import loop
import window


CFG = dict(meta={}, members=dict(local=dict(name="first", pane="%1"), far=dict(name="second", pane="%2")),
           remotes=dict(box=dict(host="other", members={"far": ["next"]})))


class Lifecycle(Case):
    def test_cli_and_engine_share_the_adapter_capability(self):
        direct = embedded_runtime.lifecycle()
        self.assertIs(direct, embedded.local_lifecycle)
        with loop._service() as channel:
            self.assertIs(embedded_runtime.lifecycle(), channel.lifecycle)
            self.assertIs(channel.lifecycle, direct)
            with patch.object(channel, "lifecycle", object()) as owned:
                self.assertIs(embedded_runtime.lifecycle(), owned)

    def test_remote_and_mismatched_targets_never_reach_the_launcher(self):
        ops, launch = embedded_runtime.lifecycle(), Mock()
        self.assertFalse(ops.detect(launch, CFG, "far", "%2"))
        calls = ((ops.add, (launch, CFG, "far", "$1")), (ops.remove, (launch, CFG, "far", "%2")),
                 (ops.remove, (launch, CFG, "local", "%2")),
                 (ops.restart, (launch, CFG, "local", "%1", dict(CFG, remotes={"box": {"members": {"local": []}}}))))
        for call, args in calls:
            with self.subTest(operation=call.__name__), self.assertRaises(No):
                call(*args)
        self.assertEqual(launch.mock_calls, [])
        for op in ("detect", "add", "remove", "rename", "restart"):
            self.assertEqual(Session.act(Mock(actions=Session.actions), op, {}), "unsupported action")

    def test_a_reused_pid_is_not_signalled(self):
        state = {"panes": {"local": dict(pid=10, birth=[1, 2])}}
        launch = Mock()
        launch.records.return_value = state
        launch.verified.return_value = True
        launch.process_started.return_value = [2, 3]
        with patch.object(member_lifecycle.os, "kill") as kill, self.assertRaisesRegex(No, "process changed"):
            embedded_runtime.lifecycle().stop_for_resume(launch, CFG, "local", "%1", state)
        kill.assert_not_called()

    def test_only_the_current_session_can_receive_the_fixed_rename(self):
        driver = Mock()
        driver.server.return_value = ["12", "34"]
        seen = dict(state="idle", session="old")
        driver.look.side_effect = [seen, dict(state="idle", session="replacement")]

        def type_line(cfg, pane, line, *, before_enter, seen):
            self.assertEqual((pane, line), ("%1", FixedLine("rename", "local", name="first")))
            before_enter()
            self.fail("the replacement received Enter")

        driver.type_line.side_effect = type_line
        claim = Mock()
        with self.assertRaises(Changed):
            embedded_runtime.lifecycle().rename_session(driver, CFG, "local", seen, claim)
        claim.assert_not_called()


class DeadPane(unittest.TestCase):
    def test_a_dead_pane_requires_its_recorded_window_even_without_a_pid(self):
        with PrivateTmux() as server:
            server.run("new-session", "-d", "cat")
            server.run("set-option", "-wg", "remain-on-exit", "on")
            pane = server.run("new-window", "-d", "-P", "-F", "#{pane_id}", "true").strip()
            cfg = dict(meta=dict(tmux=server.socket))
            driver = lifecycle(cfg, window)
            row = next(r for r in driver.panes() if r[4] == pane)
            self.assertEqual(row[6], "1")
            stale = [*row[:3], "@999", *row[4:]]
            self.assertFalse(driver.remove_dead(stale))
            self.assertIn(row, driver.panes())
            self.assertTrue(driver.remove_dead(row))
            self.assertFalse(any(r[4] == pane for r in driver.panes()))


class Labels(unittest.TestCase):
    def test_only_local_roster_members_supply_labels(self):
        ops = Mock()
        ops.server.return_value = ["12", "34"]
        ops.windows.return_value = {"%1": ("@1", "$1", 0, "1"), "%2": ("@2", "$1", 1, "0")}
        with patch.object(window, "operations", return_value=ops):
            window.title(CFG, pin=["12", "34"])
            window.title(CFG, pin=["12", "33"])
        ops.rename.assert_called_once_with("@1", [("%1", "first")], pin=["12", "34"])

    def test_zellij_refuses_a_replaced_server_and_a_moved_pane(self):
        action = Mock()
        pin = ["12", "34"]
        for born, window_id, expected in (("99", "@1", False), ("34", "@2", False), ("34", "@1", True)):
            with self.subTest(born=born, window=window_id):
                row = dict(pane_id="%1", pane_dead="0", window_id=window_id, pid="12", start_time=born)
                backend = SimpleNamespace(server=lambda: ["12", born], panes=lambda: [row], capture=None, focus=None, _action=action)
                action.reset_mock()
                ZellijWindows(backend).rename("@1", [("%1", "first")], pin=pin)
                self.assertEqual(action.called, expected)

    def test_tmux_refuses_a_label_after_a_member_moves_out_of_the_window(self):
        with PrivateTmux() as server:
            first = server.run("new-session", "-d", "-P", "-F", "#{pane_id}", "-n", "original", "cat").strip()
            second = server.run("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", first, "cat").strip()
            ops = window.operations(dict(meta=dict(tmux=server.socket)))
            pin, target = ops.server(), ops.windows()[first][0]
            members = [(first, "first"), (second, "second")]
            server.run("break-pane", "-d", "-s", second)
            ops.rename(target, members, pin=pin)
            title = lambda: server.run("display-message", "-pt", first, "#{window_name}").strip()
            self.assertEqual(title(), "original")
            ops.rename(target, members[:1], pin=pin)
            self.assertEqual(title(), "first")
