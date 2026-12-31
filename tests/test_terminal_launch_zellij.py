"""Interactive shells on one private Zellij server."""
from dataclasses import replace
import fcntl
import pty
import struct
import termios
import threading
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from test_eng import Case, eng, ROOT
from private_processes import Ledger
from private_tmux import _reap
from agents import shell, zellij
from agents.terminal_launch import COLUMNS
from domain.errors import No
import team_launch
import team_start
import team_resize
from agents.terminal_launch_zellij import ZellijLaunch
from store.state import value


LEAD = """
import os, sys, time, traceback
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {eng!r})
import eng, team_start
while not Path("ready").exists():
    time.sleep(.1)
try:
    cfg = eng.team()
    here = team_start.caller(cfg)
    with patch("window.seats", return_value=lambda pid: (here[4], 1)), patch("window.carriers", return_value=dict()), patch("loop.tops", return_value=dict()):
        borrowed, *_ = team_start._adoption(cfg, "lead", here, dict(), here[:2], "zellij:" + os.environ["ZELLIJ_SESSION_NAME"])
        assert borrowed["borrowed"]["lead"]["pid"] == os.getppid() and not borrowed["panes"]
        result = team_start.add_member(eng.team, eng.data, eng.write, "lead", "extra", "codex", "sample", apply=True)
except Exception:
    result = traceback.format_exc()
Path("result.tmp").write_text(result)
Path("result.tmp").replace("result")
"""


def start_client(case, command, root):
    master, slave = pty.openpty()
    case.addCleanup(os.close, master)
    stop = threading.Event()

    # On macOS close(master) can block behind a reader while any slave is open.
    def drain():
        while not stop.is_set():
            try:
                if not os.read(master, 8192):
                    return
            except BlockingIOError:
                stop.wait(.02)
            except OSError:
                return

    def finish():
        try:
            client.wait(timeout=1)
        except subprocess.TimeoutExpired:
            _reap(client)
        finally:
            stop.set()
            if reader.ident is not None:
                reader.join(timeout=1)
                case.assertFalse(reader.is_alive(), "terminal reader still running")

    reader = threading.Thread(target=drain, daemon=True)
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        os.set_blocking(master, False)
        client = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, cwd=root)
        case.addCleanup(finish)
    finally:
        os.close(slave)
    reader.start()
    return client


class Cleanup(unittest.TestCase):
    def test_stuck_client_and_another_open_slave(self):
        with tempfile.TemporaryDirectory() as root:
            master, slave = pty.openpty()
            other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(9)"], stdin=slave)
            self.addCleanup(_reap, other)
            case = unittest.TestCase()
            self.addCleanup(case.doCleanups)
            code = ("import signal, time, pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "pathlib.Path('ready').touch(); time.sleep(9)")
            with patch.object(pty, "openpty", return_value=(master, slave)):
                client = start_client(case, [sys.executable, "-c", code], root)
            end = time.monotonic() + 4
            while not Path(root, "ready").exists():
                self.assertLess(time.monotonic(), end)
                time.sleep(.02)
            self.assertTrue(case.doCleanups())
            self.assertEqual(client.returncode, -signal.SIGKILL)
            self.assertIsNone(other.poll())

    def test_replacement_session_is_left_alone(self):
        case = Native("test_interactive_launch")
        case.name, case.pin, case.server, case.root = "sample", ["11", "12"], None, None
        with patch.object(zellij, "_processes", return_value={}), \
                patch.object(zellij, "_server", return_value=["11", "13"]), patch("subprocess.run") as cli:
            case.stop_session()
            cli.assert_not_called()


@unittest.skipUnless(shutil.which("zellij") and Path("/bin/zsh").is_file(), "requires zellij and zsh")
class Native(Case):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.name = "test-" + uuid.uuid4().hex[:12]
        config = self.root / "config.kdl"
        config.write_text('show_startup_tips false\ndefault_layout "compact"\n')
        (self.root / ".zshrc").write_text("PS1='sample> '\nunset HISTFILE\npreexec() { fc -ln -1 >> \"$HOME/history\" }\n")
        env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"], HOME=str(self.root),
                   ZELLIJ_SOCKET_DIR=str(self.root), ZELLIJ_CONFIG_FILE=str(config),
                   SHELL="/bin/zsh", TERM="xterm-256color", ENG_DIR=self.team, TMUX_TMPDIR=self.dir)
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        records = tempfile.TemporaryFile(dir=self.root)
        self.addCleanup(records.close)
        self.session = zellij.Zellij(self.name)
        self.pin = self.server = None
        start_client(self, ["zellij", "--session", self.name], self.root)
        self.addCleanup(self.stop_session)
        until = time.monotonic() + 10
        while not (pin := zellij._server(self.name, zellij._processes())):
            self.assertLess(time.monotonic(), until)
            time.sleep(.1)
        self.pin = pin
        server = Ledger(records.fileno())
        server.add(int(pin[0]), "private Zellij server")
        self.assertEqual(zellij._server(self.name, zellij._processes()), pin)
        self.assertTrue(server.alive())
        self.server = server
        while not self.session.panes():
            self.assertLess(time.monotonic(), until)
            time.sleep(.1)
        self.cfg = eng.team()
        self.cfg["meta"].update(repo=str(self.root), terminal={"adapter": "zellij", "session": self.name})
        self.cfg["members"] = {"one": dict(name="worker", group="group", levels=self.cfg["levels"], agent="codex", model="sample")}

    def stop_session(self):
        try:
            current = zellij._server(self.name, zellij._processes())
            if current and (not self.pin or current == self.pin):
                subprocess.run(["zellij", "kill-session", self.name], cwd=self.root, timeout=3,
                               capture_output=True, check=True)
        finally:
            # The socket can disappear before the server exits.
            if self.server:
                self.server.end()
                self.assertFalse(self.server.alive())

    def test_cleanup_after_socket_loss(self):
        socket, = (path for path in self.root.glob("*/" + self.name) if path.is_socket())
        socket.unlink()
        self.stop_session()
        self.assertFalse(self.server.alive())

    def standins(self):
        for name in ("codex", "claude", "monitor"):
            path = self.root / name
            body = LEAD.format(eng=str(Path(ROOT, "eng"))) if name == "claude" else ""
            path.write_text(f"#!{team_launch._executable(os.getpid())}\n{body}\nimport time\ntime.sleep(600)\n")
            path.chmod(0o700)

    def test_interactive_launch(self):
        self.standins()
        cfg = self.cfg
        pane = team_launch._spawn(cfg, "one", None, team_launch.command(cfg, "one"))
        record = team_launch.records()["panes"]["one"]
        self.assertNotEqual(record["pid"], record["shell"]["pid"])
        self.assertEqual(record["prompt"], "sample> ")
        self.assertTrue(team_launch.owned(cfg, "one", pane))
        self.assertFalse(team_launch.owned(cfg, "one", "%0"))
        self.assertEqual(team_resize._rows(cfg)[pane][3], record["window"])
        self.assertIn("ENG_MEMBER=one", (self.root / "history").read_text())
        cfg["members"]["one"]["pane"] = pane
        idle = replace(team_launch.adapter("codex"), probe=lambda *_: {"state": "idle"})
        with patch("window.seats"), patch.object(team_launch, "adapter", return_value=idle):
            self.assertEqual(team_launch.restart_owned(cfg, "one", pane, cfg), pane)
            self.assertEqual(team_launch.records()["panes"]["one"]["shell"], record["shell"])
            self.assertTrue(team_launch.stop_owned(cfg, "one", pane))
        self.assertFalse(team_launch.owned(cfg, "one", pane))

    def test_prepare_and_add(self):
        self.standins()
        cfg = self.cfg
        with patch("loop.signs", return_value=({}, {})), patch.object(shell, "loop_command", return_value=[str(self.root / "monitor")]):
            self.assertTrue(team_start.prepare(cfg, None))
        state = team_launch.records()
        self.assertEqual(state["server"], "zellij:" + self.name)
        self.assertEqual(set(state["panes"]), {shell.LOOP, "one", "lead"})
        self.assertEqual(len({r["window"] for r in state["panes"].values()}), 3)
        self.assertTrue(all("shell" in record for record in state["panes"].values()))
        eng.write(cfg)
        with eng.data() as db:
            value(db, "tmux", state["session"][:2])
        (self.root / "ready").touch()
        until = time.monotonic() + 180
        while not (self.root / "result").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.1)
        self.assertIn("Added", (self.root / "result").read_text())
        self.assertTrue(team_launch.owned(eng.team(), "extra", eng.team()["members"]["extra"]["pane"]))
        self.assertEqual(len({r["window"] for r in team_launch.records()["panes"].values()}), 4)


class Guards(unittest.TestCase):
    def setUp(self):
        self.driver = ZellijLaunch("sample")
        self.row = ["11", "123", "$11", "@2", "%3", "44", "0", "sample"]
        self.item = dict(zip(COLUMNS, self.row), shell_command="shell", pane_current_command="zsh",
                         pane_tty="tty", cwd="/", cursor_x="8", cursor_y="0", pane_width="80", pane_height="30",
                         window_active="1", window_name="existing")
        self.parent = {"pid": 44, "image": "/bin/zsh"}

    def test_wrong_pin_and_duplicate_name_prevent_creation(self):
        with patch.object(self.driver.client, "panes", return_value=[self.item]), patch.object(self.driver.client, "_action") as act:
            self.assertEqual(self.driver.initial({}, self.row[:2]), self.row)
            with self.assertRaises(No):
                self.driver.initial({}, ["11", "124"])
            with self.assertRaises(No):
                self.driver.open(None, (["11", "124", "$11"], "", "new", "/"), {"new"})
            with self.assertRaises(No):
                self.driver.open(None, (self.row[:3], "", "existing", "/"), {"existing"})
            act.assert_not_called()

    def test_borrowed_lead_is_never_owned(self):
        cfg = {"meta": {"project": "test", "lead": ["lead"], "terminal": {"adapter": "zellij", "session": "sample"}},
               "members": {}}
        with patch.dict(os.environ, {"ZELLIJ_SESSION_NAME": "sample", "ZELLIJ_PANE_ID": "3"}, clear=True), \
                patch.object(ZellijLaunch, "panes", return_value=[self.row]), patch("team_launch.folder", return_value="/"), \
                patch("team_launch.identity", return_value=self.parent), patch("team_start.folder", return_value="/"), \
                patch("engine.start_adoption.ancestry") as ancestry, patch("window.seats"), \
                patch("window.carriers", return_value={}), patch("loop.tops", return_value={}):
            here = team_start.caller(cfg)
            state, *_ = team_start._adoption(cfg, "lead", here, {}, self.row[:2], "zellij:sample")
            ancestry.assert_called_once_with(44, "/", "zellij")
            self.assertEqual(state["borrowed"], {"lead": self.parent})
            self.assertFalse(team_launch.verified(cfg, state, "lead", "%3", [here]))
            os.environ["ZELLIJ_SESSION_NAME"] = "other"
            with self.assertRaises(No):
                team_start.caller(cfg)

    def test_exact_echo_and_single_writable_pane(self):
        with patch.object(self.driver.client, "_snapshot") as snapshot, patch.object(self.driver.client, "_action") as action, \
                patch.object(shell, "editing", return_value=True), patch.object(shell, "foreground", return_value=44):
            snapshot.return_value = [(self.item, True)]
            action.return_value = "sample>\n"
            self.driver.verify_shell("%3", "/", "existing")
            prompt, fields = self.driver.prompt(self.row, self.parent, "")
            self.assertEqual((prompt, fields["window_name"]), ("sample> ", "existing"))
            with patch.dict(self.item, window_name="changed"), self.assertRaises(No):
                self.driver.prompt(self.row, self.parent, "")
            action.return_value = "sample> abc\n"
            self.item["cursor_x"] = "11"
            self.assertTrue(self.driver.prompt(self.row, self.parent, "sample> abc"))
            self.assertIsNone(self.driver.prompt(self.row, self.parent, "sample> xyz"))
            self.assertFalse(self.driver.submit("%3", "abc", self.item, True))
            for group in ([(self.item, False)], [(self.item, True)] * 2):
                snapshot.return_value = group
                with self.assertRaises(No):
                    self.driver.prompt(self.row, self.parent, "")

    def test_shell_is_created_alone_without_focus(self):
        tab = dict(self.item, window_id="@3", pane_id="%4", window_name="next", shell_command="/bin/zsh -is -- aem-" + "0" * 32)
        with patch.dict(os.environ, SHELL="/bin/zsh"), patch("os.access", return_value=True), \
                patch("uuid.uuid4", return_value=uuid.UUID(int=0)), \
                patch.object(self.driver.client, "panes", side_effect=[[self.item], [self.item, tab]]), \
                patch.object(self.driver.client, "_action", return_value="3\n") as action:
            row = self.driver.open(self.row, (self.row[:3], "sample", "next", "/"), {"next"})
            self.assertEqual(row[4], "%4")
            action.assert_called_once_with("new-tab", "--name", "next", "--no-focus", "--cwd", "/",
                                           "--close-on-exit", "--", "/bin/zsh", "-is", "--", "aem-" + "0" * 32)

    def test_only_a_fixed_launch_line_then_enter(self):
        cfg = {"members": {}}
        with patch.object(shell, "loop_command", return_value=["monitor"]), patch.object(self.driver.client, "send") as send:
            line = shell.LaunchLine(cfg, shell.LOOP, "/", ["monitor"])
            self.assertFalse(self.driver.submit("%3", str(line), self.item, False))
            self.assertFalse(self.driver.submit("%3", str(line), self.item, True))
            send.assert_not_called()
            self.driver.submit("%3", line, self.item, False)
            self.driver.submit("%3", line, self.item, True)
            self.assertEqual([args.args for args in send.call_args_list], [("%3", line, self.item), ("%3", None, self.item)])

    def test_legacy_socket_and_explicit_tmux_keep_the_same_ownership_scope(self):
        legacy = {"meta": {"project": "test", "tmux": "sample"}}
        explicit = {"meta": {"project": "test", "terminal": {"adapter": "tmux", "socket": "sample"}}}
        native = {"meta": {"project": "test", "terminal": {"adapter": "zellij", "session": "sample"}}}
        with patch("team_launch.folder", return_value="/"):
            state = team_launch.session_record(legacy, self.row)
        self.assertTrue(team_launch.same_session(explicit, state, self.row))
        self.assertFalse(team_launch.same_session(native, state, self.row))
        with self.assertRaises(No):
            team_start._check_scope(native, state)

    def test_recovery_requires_the_same_server_and_a_shell_record(self):
        saved = {"name": "sample", "session": self.row[:3]}
        with patch.object(self.driver.client, "panes", return_value=[self.item]), patch.object(self.driver.client, "_action") as act:
            self.assertEqual(self.driver.initial(saved, self.row[:2]), self.row)
            with self.assertRaises(No):
                self.driver.initial(saved, ["11", "456"])
            with self.assertRaises(No):
                self.driver.initial(dict(saved, session=["11", "456", "$11"]), None)
            with self.assertRaises(No):
                self.driver.earlier("0" * 32)
            with self.assertRaises(No):
                self.driver.legacy_exit("%3", False)
            with self.assertRaises(No):
                self.driver.remove_dead("%3")
            act.assert_not_called()

    def test_unproven_or_shared_shell_blocks_shutdown(self):
        with patch.object(self.driver.client, "_snapshot") as snapshot, patch.object(self.driver.client, "_action") as act:
            for item, ok in [(dict(self.item, shell_command=""), True), (self.item, False)]:
                snapshot.return_value = [(item, ok)]
                with self.assertRaises(No):
                    self.driver.check_shell(self.row)
            snapshot.return_value = [(self.item, True), (dict(self.item, pane_id="%4"), True)]
            self.assertFalse(self.driver.remove("%3", self.item))
            act.assert_not_called()
