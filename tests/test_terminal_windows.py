"""Window operations using fixtures and a private Zellij session."""
from contextlib import nullcontext
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

from private_tmux import PrivateTmux
from test_eng import eng
from agents import terminal
from domain.values import FixedLine
from engine.round_delivery import Gate
import dash
import loop
import team_windows
import window


def team(session="example"):
    return {"meta": {"terminal": {"adapter": "zellij", "session": session}, "lead": ["lead"],
                     "lead_panes": {"lead": "%3"}, "loop_pane": "%4"},
            "members": {"member": {"name": "worker", "pane": "%5"}}}


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("tmux"), "requires macOS ps and tmux")
class CarrierPlacement(unittest.TestCase):
    def test_nested_terminal_is_ignored_but_a_conflict_on_the_pane_blocks_delivery(self):
        fixture = """
import os, pty, sys
read_end, write_end = os.pipe()
nested, ready = sys.argv[1:]
pid = pty.fork()[0] if nested == 'yes' else os.fork()
if pid == 0:
    os.close(write_end)
    os.set_inheritable(read_end, True)
    child = 'import os, sys; open(sys.argv[1], "w").close(); os.read(int(sys.argv[2]), 1)'
    os.execve(sys.executable, [sys.executable, '-c', child, ready, str(read_end)],
              dict(os.environ, ENG_MEMBER='fixture'))
os.close(read_end)
os.waitpid(pid, 0)
"""
        for nested in ("yes", "no"):
            with self.subTest(nested=nested), tempfile.TemporaryDirectory() as folder, PrivateTmux() as server:
                ready = Path(folder, "ready")
                pane = server.run("new-session", "-dP", "-F", "#{pane_id}", "-e", "ENG_MEMBER=worker",
                                  sys.executable, "-c", fixture, nested, str(ready)).strip()
                end = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < end:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                cfg = {"meta": {"tmux": server.socket}, "members": {"worker": {"name": "worker", "agent": "codex"}}}
                with patch("loop.tops", return_value={}):
                    signs = loop.signs(cfg)
                with patch("engine.round_delivery.value", return_value="live"), patch("engine.member_placement.value") as value:
                    value.return_value = None
                    gate = Gate(lambda: nullcontext(object()), lambda: cfg, None, loop.placed)
                    observed = {"members": {"worker": {"pane": pane}}}
                    with gate.recheck(observed, "worker", signs) as (_, deliverable):
                        if nested == "yes":
                            self.assertEqual(signs[1], {pane: {"worker"}})
                            self.assertEqual(deliverable["members"]["worker"]["pane"], pane)
                        else:
                            self.assertEqual(signs[1], {pane: {"worker", "fixture"}})
                            self.assertIsNone(deliverable)


class Adapter(unittest.TestCase):
    def setUp(self):
        self.cfg = team()
        self.driver = Mock(session="example")
        self.pin = ["10", "20"]
        self.driver.server.return_value = self.pin
        self.order = [0, 5, 1, 4, 3]
        self.names = {i: f"room {i}" for i in self.order}
        self.title = "start"
        self.pid = "30"
        self.y = "1"
        self.echo = ""
        self.actions = []
        self.driver.run.side_effect = self.listing
        self.driver.panes.side_effect = self.panes
        self.driver._action.side_effect = self.action
        self.driver.capture.side_effect = lambda pane, styled=False: f"{window.RULE}\n{window.PROMPT}{self.echo}\n{window.RULE}\n"
        dispatch = patch.object(terminal, "backend", return_value=self.driver)
        dispatch.start()
        self.addCleanup(dispatch.stop)

    def panes(self):
        return [dict(session_name="example", pid="10", start_time="20", session_id="$10", window_id=f"@{i}",
                     window_index=str(n), window_name=self.names[i], window_active=str(int(i == 0)),
                     pane_id=f"%{i}", pane_pid=self.pid, pane_dead="0", pane_tty="/dev/sample", pane_width="80",
                     pane_height="24", cursor_x=str(1 + len(self.echo)), cursor_y=self.y)
                for n, i in enumerate(self.order, 1)]

    def listing(self, action, *flags):
        if action == "list-tabs":
            return json.dumps([dict(tab_id=i, position=n, active=i == 0) for n, i in enumerate(self.order)])
        if action == "list-panes":
            return json.dumps([dict(id=3, title=self.title, is_plugin=False)])
        if action == "move-tab":
            return self.driver._action(action, *flags)
        self.fail(action)

    def action(self, action, *words):
        if action == "list-tabs":
            return self.listing(action, *words)
        flag, target, *args = words
        self.actions.append((action, flag, target, *args))
        if action == "move-tab":
            self.assertEqual(flag, "-t")
            tab = int(target)
            i = self.order.index(tab)
            n = i - 1 if args == ["left"] else i + 1
            self.order[i], self.order[n] = self.order[n], self.order[i]
        elif action == "rename-pane":
            self.assertEqual((flag, target), ("--pane-id", "terminal_3"))
            self.title = args[-1]
        return ""

    def test_legacy_tmux_cannot_run_against_zellij(self):
        with patch("window.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "ok", "")) as run:
            self.assertIsNone(window.tmux(self.cfg, "list-panes"))
            run.assert_not_called()
            tmux = {"meta": {"terminal": {"adapter": "tmux", "socket": "private"}}}
            self.assertEqual(window.tmux(tmux, "list-panes"), "ok")
            self.assertEqual(run.call_args.args[0], ["tmux", "-L", "private", "list-panes"])
            self.assertNotIn("TMUX", run.call_args.kwargs["env"])

    def test_dashboard_observation_and_focus_check_the_configured_server(self):
        source = Mock()
        source.team.return_value = self.cfg
        source.placed.return_value = {"members": self.cfg["members"], "numbered": {"member"}}
        with patch.object(dash, "_configured", return_value=source), patch.object(dash, "copied", return_value=nullcontext()), \
                patch.object(dash, "read", return_value=["10", "19"]) as read:
            self.assertIsNone(dash.member_window("member", switch=True))
            self.driver.focus.assert_not_called()
            read.return_value = self.pin
            self.assertEqual(dash.member_window("member"), "example:2 room 5 %5")
            self.driver.focus.return_value = True
            self.assertTrue(dash.member_window("member", switch=True))
            self.driver.focus.assert_called_once_with("%5")

    def test_guard_checks_echo_after_callback_and_sends_only_to_the_original_pane(self):
        line = FixedLine("clear", "worker")

        def send(pane, key, expected):
            self.assertEqual((pane, expected["pane_pid"], expected["cursor_x"]), ("%3", "30", str(1 + len(self.echo))))
            if key is not None:
                self.echo = key
            return True

        self.driver.send.side_effect = send
        with patch("agents.terminal_windows_zellij.time.sleep"):
            with self.assertRaises(TypeError):
                window.type_line(self.cfg, "%3", "/clear")
            self.driver.send.assert_not_called()
            self.assertIsNone(window.type_line(self.cfg, "%3", line))
            self.assertEqual([call.args[1] for call in self.driver.send.call_args_list], [line, None])
            for change in (lambda: setattr(self, "echo", "draft"), lambda: setattr(self, "pid", "31")):
                self.driver.send.reset_mock()
                self.echo, self.pid = "", "30"
                self.assertIn("changed before Enter", window.type_line(self.cfg, "%3", line, change))
                self.driver.send.assert_called_once()

    def test_unproved_cursor_and_draft_are_never_typed_into(self):
        line = FixedLine("clear", "worker")
        self.y = ""
        self.assertIn("no input line", window.type_line(self.cfg, "%3", line))
        self.y, self.echo = "1", "draft"
        self.assertIn("text stands", window.type_line(self.cfg, "%3", line))
        self.driver.send.assert_not_called()

    def test_timer_reads_only_the_configured_driver(self):
        self.driver.capture.side_effect = None
        self.driver.capture.return_value = ">\n5m timer running"
        self.assertEqual(window.screen_timer(self.cfg, "%3", 100), 400)
        self.driver.capture.assert_called_once_with("%3")

    def test_title_restore_requires_the_original_terminal_and_title(self):
        tty = Mock()
        with patch("os.ttyname", return_value="/dev/sample"), patch.dict(os.environ, ZELLIJ_SESSION_NAME="other", ZELLIJ_PANE_ID="3"):
            with window.team_dashboard_title(self.cfg, tty):
                self.assertEqual(self.title, "start")
            self.assertEqual(self.actions, [])
        with patch("os.ttyname", return_value="/dev/sample"), patch.dict(os.environ, ZELLIJ_SESSION_NAME="example", ZELLIJ_PANE_ID="3"):
            with window.team_dashboard_title(self.cfg, tty):
                self.assertEqual(self.title, "AEM")
            self.assertEqual(self.title, "start")
            with window.team_dashboard_title(self.cfg, tty):
                self.title = "user"
            self.assertEqual(self.title, "user")
            with window.team_dashboard_title(self.cfg, tty):
                self.pid = "31"
            self.assertEqual(self.title, "AEM")

    def test_reshuffle_moves_only_team_tabs_and_rechecks_membership(self):
        with patch.object(team_windows, "_running_loop", return_value=None):
            plan, _ = team_windows.reshuffle(self.cfg)
            self.assertEqual(plan["members"]["member"]["window"], 3)
            self.assertEqual(self.actions, [])
            team_windows.reshuffle(self.cfg, apply=True)
        self.assertEqual(self.order, [3, 4, 5, 0, 1])
        self.assertTrue(self.actions)
        self.assertTrue(all(action[:2] == ("move-tab", "-t") and action[2] in {"3", "4", "5"}
                            for action in self.actions))
        self.order = [0, 5, 1, 4, 3]
        self.actions.clear()

        def changed(*args):
            result = self.action(*args)
            if args[0] == "move-tab":
                self.pid = "31"
            return result

        self.driver._action.side_effect = changed
        with patch.object(team_windows, "_running_loop", return_value=None):
            with self.assertRaisesRegex(eng.No, "panes changed"):
                team_windows.reshuffle(self.cfg, apply=True)
        self.assertEqual(len(self.actions), 1)

    def test_moves_refuse_another_session_or_an_unavailable_position(self):
        for todo in ([('@3', '$11', 2)], [('@3', '$10', 0)], [('@3', '$10', 6)]):
            with self.subTest(todo=todo), self.assertRaisesRegex(eng.No, "positions 1 through 5"):
                window.move(self.cfg, todo)
        self.assertEqual(self.actions, [])
        window.move(self.cfg, [("@3", "$10", 2), ("@5", "$10", 5)])
        self.assertEqual(self.order, [0, 3, 1, 4, 5])
        self.assertTrue(all(action[2] in {"3", "5"} for action in self.actions))


@unittest.skipUnless(shutil.which("zellij"), "zellij is unavailable")
class Native(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.folder, self.session = temp.name, "test-" + uuid.uuid4().hex[:12]
        config = Path(self.folder, "config.kdl")
        config.write_text('show_startup_tips false\ndefault_layout "compact"\n')
        env = dict(PATH=os.environ["PATH"], HOME=self.folder, XDG_RUNTIME_DIR=self.folder, ZELLIJ_SOCKET_DIR=self.folder,
                   SHELL="/bin/sh", TERM="xterm-256color", ENG_DIR=self.folder, ZELLIJ_CONFIG_FILE=str(config))
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.cli("attach", "--create-background", self.session)
        self.addCleanup(self.cli, "kill-session", self.session)

    def cli(self, *args):
        result = subprocess.run(["zellij", *args], cwd=self.folder, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_tab_title_location_and_move_in_private_session(self):
        def action(*args):
            return self.cli("--session", self.session, "action", *args)

        cfg = team(self.session)
        member_tab = action("new-tab", "--no-focus", "--name", "member").strip()
        self.assertRegex(member_tab, r"^[0-9]+$")
        target = action("new-pane", "--no-focus", "--tab-id", member_tab, "--", sys.executable, "-c",
                        "import time; time.sleep(300)").strip()
        self.assertRegex(target, r"^terminal_[0-9]+$")
        pane = "%" + target.split("_")[1]
        driver = terminal.backend(cfg)
        until = time.monotonic() + 20
        while True:
            rows = driver.panes()
            member = next((r for r in rows if r["pane_id"] == pane and r["pane_dead"] == "0"), None)
            if member:
                break
            self.assertLess(time.monotonic(), until, [r["pane_id"] for r in rows])
            time.sleep(0.05)
        cfg["members"]["member"]["pane"] = pane
        window.title(cfg, pin=[member["pid"], member["start_time"]])
        self.assertIn("worker", window.location(cfg, pane))
        self.assertFalse(window.select_window(cfg, pane))
        window.move(cfg, [(member["window_id"], member["session_id"], 1)])
        tabs = json.loads(action("list-tabs", "--all", "--json"))
        self.assertEqual([(row["tab_id"], row["name"]) for row in tabs if row["position"] == 0],
                         [(int(member_tab), "worker")])
