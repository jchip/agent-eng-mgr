"""Native integration with a unique, disposable Zellij server and no inherited client."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import zellij
from agents.shell import LaunchLine, LOOP, loop_command
from agents.zellij import Zellij
from domain.values import FixedLine, ActionKind


@unittest.skipUnless(shutil.which("zellij"), "requires zellij")
class Native(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        name = "test-" + uuid.uuid4().hex[:12]
        env = dict(PATH=os.environ["PATH"], HOME=temp.name, XDG_RUNTIME_DIR=temp.name,
                   ZELLIJ_SOCKET_DIR=temp.name, SHELL="/bin/sh", TERM="xterm-256color")
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.name, self.folder = name, temp.name
        Path(temp.name, "config.kdl").write_text('show_startup_tips false\ndefault_layout "compact"\n')
        os.environ['ZELLIJ_CONFIG_FILE'] = str(Path(temp.name, "config.kdl"))
        self.addCleanup(self.stop_server)
        self.cli("attach", "--create-background", name)

    def stop_server(self):
        pin = zellij._server(self.name, zellij._processes())
        self.cli("kill-session", self.name)
        until = time.monotonic() + 5
        while pin and zellij.process_started(int(pin[0])):
            self.assertLess(time.monotonic(), until, "private server did not exit")
            time.sleep(.05)
        self.assertIsNone(zellij._server(self.name, zellij._processes()))

    def cli(self, *args):
        result = subprocess.run(["zellij", *args], capture_output=True, text=True, timeout=8, cwd=self.folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_private_session(self):
        session = Zellij(self.name)
        line = FixedLine(ActionKind.COMPACT, "member")
        script = "import os,time;print('ready', os.getpid(), os.ttyname(0), flush=True);time.sleep(60)"
        until = time.monotonic() + 8
        while not (original := session.panes()):
            self.assertLess(time.monotonic(), until)
            time.sleep(.05)
        self.assertEqual(len(original), 1)
        shell = original[0]["pane_id"]
        target = self.cli("--session", self.name, "action", "new-pane", "--", sys.executable, "-c", script).strip()
        self.assertRegex(target, r"^terminal_[0-9]+$")
        pane = "%" + target.split("_")[1]
        self.assertNotEqual(shell, pane)
        until = time.monotonic() + 8
        while "ready " not in (session.capture(pane) or ""):
            self.assertLess(time.monotonic(), until)
            time.sleep(.05)
        row = next(row for row in session.panes() if row["pane_id"] == pane)
        self.assertEqual([row["pid"], row["start_time"]], session.server())
        self.assertTrue(row["pane_pid"].isdecimal())
        self.assertTrue(row["pane_tty"].startswith("/dev/"))
        self.assertTrue(all(n.isdecimal() for n in session.server()))
        self.assertIn("ready " + row["pane_pid"] + " " + row["pane_tty"], session.capture(pane))
        self.assertIn("\x1b[", session.capture(pane, styled=True))
        self.assertEqual((row["cursor_x"], row["cursor_y"]), ("0", "1"))
        self.assertFalse(session.focus(pane))
        self.assertIsNone(session.capture("%999999"))
        other = session.capture(shell)
        fields = {k: row[k] for k in ("pid", "start_time", "pane_id", "pane_pid", "pane_tty", "cursor_x")}
        self.assertFalse(session.send(pane, line, dict(fields, pane_pid="0")))
        self.assertTrue(session.send(pane, line, fields))
        until = time.monotonic() + 8
        while str(line) not in (session.capture(pane) or ""):
            self.assertLess(time.monotonic(), until)
            time.sleep(.05)
        self.assertFalse(session.send(pane, None, fields))
        self.assertTrue(session.send(pane, None, dict(fields, cursor_x=str(len(line)))))
        self.assertEqual(next(r["cursor_y"] for r in session.panes() if r["pane_id"] == pane), "2")
        self.assertEqual(session.capture(shell), other)
        self.assertEqual(next(r["pane_active"] for r in session.panes() if r["pane_id"] == pane), row["pane_active"])
        self.assertIsNone(Zellij(self.name[:-1]).server())
        with patch.dict(os.environ, ZELLIJ_SESSION_NAME=self.name, ZELLIJ_PANE_ID=shell[1:]):
            self.assertTrue(session.focus(pane))
            self.assertEqual(next(r["pane_active"] for r in session.panes() if r["pane_id"] == pane), "1")
        self.assertTrue(json.loads(session.run("list-tabs", "--json")))


class Guard(unittest.TestCase):
    def setUp(self):
        self.session = Zellij("sample")
        self.line = FixedLine(ActionKind.COMPACT, "worker")
        self.pin = ["12", "34"]
        self.tab = dict(tab_id=5, name="one", position=1, active=True, is_sync_panes_active=False)
        self.pane = dict(tab_id=5, id=7, is_plugin=False, is_focused=False, exited=False, is_held=False,
                         is_suppressed=False, is_selectable=True, pane_x=3, pane_y=1, pane_content_x=4,
                         pane_content_y=2, cursor_coordinates_in_pane=[4, 10], pane_content_columns=80, pane_content_rows=24)
        self.actions = []
        self.fields = dict(pane_id="%7", pid="12", start_time="34", window_id="@5", cursor_x="3", cursor_y="9")

        def action(*args):
            if args[0] == "list-tabs":
                return json.dumps([self.tab])
            if args[0] == "list-panes":
                return json.dumps([self.pane])
            self.actions.append(args)
            return ""

        for target, name, value in ((zellij, "_processes", lambda: {}), (zellij, "_server", lambda *a: self.pin),
                                    (self.session, "_action", action)):
            guard = patch.object(target, name, value)
            guard.start()
            self.addCleanup(guard.stop)

    def test_only_explicit_session_and_terminal_ids(self):
        for session in ("", None, "--help", "one/two"):
            with self.assertRaises(ValueError):
                Zellij(session)
        for pane in ("7", "terminal_7", "plugin_7", "%07", "%7\n", None):
            self.assertFalse(self.session.send(pane, self.line, self.fields))
            self.assertIsNone(self.session.capture(pane))
        with patch.dict(os.environ, ZELLIJ_SESSION_NAME="other", ZELLIJ_PANE_ID="7"):
            self.assertFalse(self.session.focus("%7"))
        self.assertIsNone(self.session.run("write-chars", "draft"))
        self.assertEqual(self.actions, [])

    def test_missing_proof_and_changed_fields_are_rejected(self):
        row, = self.session.panes()
        self.assertTrue(all(isinstance(field, str) for field in row.values()))
        self.assertEqual((row["session_id"], row["window_index"], row["pane_active"]), ("$12", "2", "0"))
        self.assertEqual((row["pane_pid"], row["pane_tty"], row["history_size"]), ("", "", ""))
        for fields in ({}, None, {"pane_pid": ""}, {"unknown": "0"}, {"pid": 12}, {"cursor_x": "4"},
                       {"pane_id": "%8"}, [("pid", "13"), ("pid", "12")]):
            self.assertFalse(self.session.send("%7", self.line, fields))
        for state in (True, None, 0):
            with patch.dict(self.tab, is_sync_panes_active=state):
                self.assertFalse(self.session.send("%7", self.line, self.fields))
        for key, state in (("is_plugin", True), ("exited", True), ("is_held", True), ("is_suppressed", True),
                           ("is_selectable", False), ("cursor_coordinates_in_pane", None), ("tab_id", 9)):
            with patch.dict(self.pane, {key: state}):
                self.assertFalse(self.session.send("%7", self.line, self.fields))
        with patch.object(zellij, "_server", side_effect=[self.pin, ["12", "35"]]):
            self.assertFalse(self.session.send("%7", self.line, self.fields))
        self.assertEqual(self.actions, [])

    def test_only_fixed_input_ever_reaches_the_target(self):
        for key in ("/compact", "Enter", "End", "draft", "C-c", "0\n", str.__new__(FixedLine, "draft")):
            self.assertFalse(self.session.send("%7", key, self.fields))
        self.assertEqual(self.actions, [])
        launch = LaunchLine({"members": {}}, LOOP, "/sample", loop_command("/sample", False))
        for key in (self.line, launch):
            self.assertTrue(self.session.send("%7", key, self.fields))
            self.assertEqual(self.actions.pop(), ("write-chars", "--pane-id", "terminal_7", "--", key))
        for key, codes in ((None, ["13"]), ("0", ["48"]), ("C-o", ["15"])):
            self.assertTrue(self.session.send("%7", key, self.fields))
            self.assertEqual(self.actions.pop(), ("write", "--pane-id", "terminal_7", *codes))

    def test_read_checks_fresh_server_pins_without_rebuilding_panes(self):
        with patch.object(self.session, "_snapshot", side_effect=AssertionError("redundant snapshot")), \
                patch.object(self.session, "_action", wraps=self.session._action) as action:
            self.assertEqual(self.session.capture("%7", styled=True), "")
            self.assertEqual([call.args[0] for call in action.call_args_list], ["list-panes", "dump-screen"])
            self.assertEqual(self.actions, [("dump-screen", "--pane-id", "terminal_7", "--ansi")])
            self.assertIsNone(self.session.capture("%8"))
            self.assertEqual(len(self.actions), 1)
            action.reset_mock()
            self.session.run("list-tabs", "--json")
            action.assert_called_once_with("list-tabs", "--json")
        for read in (self.session.server, lambda: self.session.capture("%7"), lambda: self.session.run("list-tabs", "--json")):
            with patch.object(zellij, "_server", side_effect=[self.pin, ["12", "35"]]):
                self.assertIsNone(read())

    def test_changed_pane_after_read_is_never_used_for_input(self):
        self.assertTrue(self.session.panes())
        self.session.capture("%7")
        self.pane["is_held"] = True
        self.assertFalse(self.session.send("%7", self.line, self.fields))
        self.assertEqual(self.actions, [("dump-screen", "--pane-id", "terminal_7")])

    def test_focus_switches_to_the_stable_tab_id_before_the_pane(self):
        here = dict(pane_id="%8", window_id="@3", pane_dead="0")
        with patch.dict(os.environ, ZELLIJ_SESSION_NAME="sample", ZELLIJ_PANE_ID="8"), \
                patch.object(self.session, "panes", return_value=[here, *self.session.panes()]):
            self.assertTrue(self.session.focus("%7"))
        self.assertEqual(self.actions, [("go-to-tab-by-id", "5"), ("focus-pane-id", "terminal_7")])

    def test_only_the_server_child_with_an_unambiguous_marker_owns_the_tty(self):
        table = {"21": ("12", "21", "22", "tty1", "shell"), "22": ("21", "22", "22", "tty1", "job"),
                 "31": ("12", "31", "31", "tty2", "other")}
        marker = [b"ZELLIJ_SESSION_NAME=sample", b"ZELLIJ_PANE_ID=7"]
        entries = {21: [], 22: marker, 31: [b"ZELLIJ_SESSION_NAME=other", b"ZELLIJ_PANE_ID=7"]}
        with patch.object(zellij, "_invocation", side_effect=lambda pid: ([], entries[pid])):
            self.assertEqual(zellij._roots(table, "12", "sample"), {7: ("21", "/dev/tty1", "job")})
            entries[21] = entries[31]
            self.assertEqual(zellij._roots(table, "12", "sample"), {})
            entries[21] = []
            entries[31] = marker
            self.assertEqual(zellij._roots(table, "12", "sample")[7], ("", "", ""))
            entries[31] = []
            table["22"] = ("21", "22", "22", "tty2", "job")
            self.assertEqual(zellij._roots(table, "12", "sample"), {})


class Processes(unittest.TestCase):
    def test_linux_preserves_the_pseudoterminal_path(self):
        rows = "21 12 21 22 pts/5 shell\n22 21 22 22 pts/5 job\n"
        with patch.object(sys, "platform", "linux"), patch.object(zellij, "_output", return_value=rows):
            table = zellij._processes()
        self.assertEqual(table["21"], ("12", "21", "22", "pts/5", "shell"))
        self.assertEqual(table["22"], ("21", "22", "22", "pts/5", "job"))

    @unittest.skipUnless(sys.platform == "darwin", "Darwin process API")
    def test_fresh_kernel_records_and_terminal_numbers(self):
        with patch.object(zellij, "_output", side_effect=AssertionError("unexpected ps")):
            row = zellij._processes()[str(os.getpid())]
            self.assertEqual(row[:2], (str(os.getppid()), str(os.getpgrp())))
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            devices = zellij._darwin_ttys()
            self.assertEqual(devices[os.fstat(slave).st_rdev], os.path.basename(os.ttyname(slave)))
            with patch.object(zellij, "_darwin_processes", side_effect=OSError):
                self.assertEqual(zellij._processes(), {})

    def test_darwin_rejects_truncation_and_unverified_processes(self):
        def listing(pids, length):
            if pids is None:
                return 3
            pids[:3] = (21, 22, 23)
            return 3

        def read(pid, flavor, arg, output, size):
            info = output._obj
            info.pid = 21 if pid == 22 else pid
            info.ppid, info.pgid, info.tpgid, info.tdev, info.name = 12, 21, 21, 7, b"shell"
            return size - 1 if pid == 23 else size

        with patch.object(zellij.ctypes, "CDLL") as load, patch.object(zellij, "_darwin_ttys", return_value={7: "ttys019"}):
            lib = load.return_value
            lib.proc_listallpids.side_effect = listing
            lib.proc_pidinfo.side_effect = read
            self.assertEqual(zellij._darwin_processes(), {"21": ("12", "21", "21", "ttys019", "shell")})
            def truncated(pids, length):
                listing(pids, length)
                return 3 if pids is None else len(pids)

            lib.proc_listallpids.side_effect = truncated
            lib.proc_pidinfo.reset_mock()
            self.assertEqual(zellij._darwin_processes(), {})
            lib.proc_pidinfo.assert_not_called()
