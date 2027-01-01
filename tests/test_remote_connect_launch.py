"""The adapter app owns one connector through launch, retries and terminal shutdown."""
from contextlib import nullcontext
import io
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from test_eng import eng      # puts the package on the path
from agents import remote_display, remote_grpc_pipe, remote_launch, remote_session, remote_ssh, remote_transport
from cli import remote, remote_dashboard
from domain.errors import No
from views.dashboard_layout import plain


class Quiet:
    """A connection that ends at once."""
    def send(self, message):
        pass

    def read(self, wait):
        return None


class ConnectLaunch(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        os.chmod(self.root, 0o700)
        self.calls = []
        for target, name, new in (
            (remote_ssh, "settings", lambda root: self.note("settings") or dict(team="t", connector="c", host="central.example")),
            (remote_ssh, "dial", self.transport),
            (remote_session, "bound", lambda root, pane_session: self.note("bound") or {}),
            (remote_launch, "prepare", lambda root: self.note(("prepare", root))),
        ):
            p = patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def note(self, what):
        self.calls.append(what)

    def transport(self, cfg, talk, wait):
        for _ in range(3):      # reconnects
            self.note("connect")
            talk(Quiet())

    def test_without_the_flag_nothing_is_started(self):
        remote.dial(str(self.root))
        self.assertEqual(self.calls, ["settings", "bound", "connect", "connect", "connect"])

    def test_launch_runs_once_before_members_are_read(self):
        remote.dial(str(self.root), True)
        self.assertEqual(self.calls, ["settings", ("prepare", self.root), "bound", "connect", "connect", "connect"])

    def test_a_refused_launch_connects_nothing(self):
        with patch.object(remote_launch, "prepare", side_effect=No("refused")), self.assertRaisesRegex(No, "refused"):
            remote.dial(str(self.root), True)
        self.assertEqual(self.calls, ["settings"])

    def test_ctrl_c_during_the_launch_ends_quietly(self):
        with patch.object(remote_launch, "prepare", side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as ended:
            remote.dial(str(self.root), True)
        self.assertEqual(ended.exception.code, 130)

    def test_ctrl_c_during_binding_releases_the_journal(self):
        with patch.object(remote_session, "bound", side_effect=KeyboardInterrupt), self.assertRaises(SystemExit) as ended:
            self.command()
        self.assertEqual(ended.exception.code, 130)
        self.command("--headless")
        self.assertEqual(self.calls.count("connect"), 3)

    def command(self, *extra, stdin=True, stdout=True):
        with tempfile.TemporaryFile() as keys, patch("sys.stdin", keys), patch.object(keys, "isatty", return_value=stdin), \
                patch.object(sys.stdout, "isatty", return_value=stdout):
            eng.main(["remote-connect", str(self.root), *extra])

    def test_headless_by_request_or_either_redirected_stream(self):
        with patch.object(eng.dash, "watch_screen", side_effect=AssertionError("unexpected dashboard")):
            self.command("--headless", "--launch")
            self.command(stdin=False)
            self.command(stdout=False)
        self.assertEqual(self.calls.count(("prepare", self.root)), 1)
        self.assertEqual(self.calls.count("connect"), 9)

    def test_one_dashboard_and_binding_across_reconnects(self):
        def watch(screen, title, own, keys, *, done):
            self.assertIs(threading.current_thread(), threading.main_thread())
            self.assertIsInstance(screen, remote_dashboard.Screen)
            self.assertTrue(finished.wait(2))
            snapshot = remote_display.read(self.root)
            snapshot["members"] = {"worker": dict(state="idle", pane="%1", terminal="tmux", pid=10)}
            with patch.object(remote_display, "read", return_value=snapshot), patch.object(remote_display, "target", return_value=None) as target:
                self.assertIn("disconnected", plain(screen.lines(80, 12)))
                target.assert_not_called()
                screen.keys(b"\r")
                target.assert_called_once()
            self.assertTrue(screen.keys(b"q"))

        def serve(*args):
            self.assertIsNot(threading.current_thread(), threading.main_thread())
            self.transport(*args)
            finished.set()

        finished = threading.Event()
        with patch.object(remote_ssh, "dial", serve), patch.object(eng.dash, "watch_screen", side_effect=watch) as shown:
            self.command("--launch")
        shown.assert_called_once()
        self.assertEqual(self.calls, ["settings", ("prepare", self.root), "bound", "connect", "connect", "connect"])
        self.assertEqual(remote_display.read(self.root)["state"], "stopped")

    def test_ctrl_d_pages_both_dashboards_and_read_eof_quits(self):
        members = {f"worker{i:02}": dict(state="idle") for i in range(30)}
        remote_session.write(self.root / remote_display.FILE, dict(version=1, updated=time.time(), state="connected", members=members))
        for control in (None, remote_transport.Control()):
            with self.subTest(integrated=bool(control)):
                screen = remote_dashboard.Screen(self.root, True, control)
                screen.lines(80, 12)
                page = screen.board.nav.page
                self.assertGreater(page, 1)
                self.assertEqual(screen.board.selected, "worker00")
                source, sink = os.pipe()
                self.addCleanup(os.close, source)
                with os.fdopen(sink, "wb", buffering=0) as keys:
                    keys.write(b"\x04")
                    self.assertTrue(eng.dash._drain(screen, [source], source, True, .1))
                    self.assertEqual(screen.board.selected, f"worker{page:02}")
                self.assertIsNone(eng.dash._drain(screen, [source], source, True, .1))

    def test_central_action_never_waits_for_a_full_pipe(self):
        source, sink = os.pipe()
        self.addCleanup(os.close, source)
        self.addCleanup(os.close, sink)
        with patch("agents.remote_connector.os.write", side_effect=[BlockingIOError(), AssertionError("retried")]) as write, \
                patch("agents.remote_connector.select.select", side_effect=AssertionError("waited with the team lock")):
            with self.assertRaises(BlockingIOError):
                remote._send_action(remote.Stream(source, sink), {})
        write.assert_called_once()
        self.assertTrue(os.get_blocking(sink))

    def test_worker_can_cancel_a_wait_for_pipe_space(self):
        control = remote_transport.Control()
        blocked = [BlockingIOError(), BlockingIOError(), AssertionError("ignored cancellation")]
        with patch("agents.remote_connector.os.write", side_effect=blocked), \
                patch("agents.remote_connector.select.select", side_effect=lambda *args: control.stop.set()) as poll:
            control.run(lambda: remote.Stream(None, 7).send({}))
        poll.assert_called_once_with([], [7], [], .1)

    def test_quitting_interrupts_backoff_without_writing_to_the_terminal(self):
        waiting = threading.Event()

        def serve(cfg, talk, wait):
            def pause(delay):
                waiting.set()
                wait(60)
                self.fail("reconnected after quit")
            remote_transport.retry("link", lambda: (False, "lost\x1b[2J\nconnection"), pause)

        def watch(screen, *args, done):
            self.assertTrue(waiting.wait(2))
            self.assertFalse(done())
            text = plain(screen.lines(100, 12))
            self.assertIn("Next try in", text)
            self.assertNotIn("\x1b", text)
            self.assertTrue(screen.keys(b"q"))

        with patch.object(remote_ssh, "dial", serve), patch.object(eng.dash, "watch_screen", watch), patch("sys.stderr", io.StringIO()) as err:
            self.command()
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(remote_display.read(self.root)["state"], "stopped")

    def test_fatal_error_ends_the_display_restores_handlers_and_is_safe_to_print(self):
        handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)}
        drawn = threading.Event()

        def fail(*args):
            self.assertTrue(drawn.wait(2))
            raise No("refused\x1b[2J\ncheck settings")

        def poll(*args):
            drawn.set()
            time.sleep(.01)
            return False

        with tempfile.TemporaryFile(mode="w+") as output, patch("sys.stdout", output), patch.object(remote_ssh, "dial", fail), \
                patch.object(eng.dash, "keys_quiet", return_value=nullcontext()), patch.object(eng.dash, "_drain", poll), \
                patch.object(os, "get_terminal_size", return_value=os.terminal_size((80, 12))):
            with self.assertRaises(SystemExit) as exit:
                self.command()
            output.seek(0)
            text = output.read()
        self.assertIn("Members", text)
        self.assertTrue(text.endswith("\x1b[?1049l"))
        self.assertEqual(str(exit.exception), "NOT DONE: refused[2J check settings")
        self.assertEqual({sig: signal.getsignal(sig) for sig in handlers}, handlers)
        self.assertEqual(remote_display.read(self.root)["state"], "stopped")

    def test_quit_while_waiting_for_the_isolated_grpc_helper(self):
        started, children, popen = threading.Event(), [], subprocess.Popen

        def helper(argv, **kwargs):
            self.assertEqual(argv[1:], ["-m", "agents.remote_grpc_pipe"])
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            children.append(popen([sys.executable, "-c", "import time; time.sleep(8)"], **kwargs))
            started.set()
            return children[-1]

        def watch(screen, *args, done):
            self.assertTrue(started.wait(2))
            self.assertFalse(done())
            self.assertTrue(screen.keys(b"\x03"))

        def serve(*args):
            remote_grpc_pipe._once(b"{}", None)

        (self.root / "grpc.json").touch()
        cfg = dict(team="t", connector="c", host="central.example")
        with patch.object(subprocess, "Popen", helper), patch.object(eng.dash, "watch_screen", watch), \
                patch.object(remote_session.remote_grpc, "settings", return_value=cfg), patch.object(remote_grpc_pipe, "dialer", return_value=serve):
            began = time.monotonic()
            self.command()
        self.assertLess(time.monotonic() - began, 3)
        self.assertIsNotNone(children[0].poll())

    def test_ssh_retry_explains_a_known_error_without_copying_private_stderr(self):
        control = remote_transport.Control()
        command = [sys.executable, "-c", "import sys; sys.stderr.write('private: Connection refused\\n')"]

        def attempt():
            return remote_ssh.once(command, lambda *args: None)

        def wait(delay):
            self.assertIn("Connection refused", control.note)
            self.assertNotIn("private", control.note)
            control.stop.set()

        control.run(lambda: remote_transport.retry("link", attempt, wait))
        self.assertIsNone(remote_transport.current.get())

    def test_quit_with_a_full_ssh_pipe(self):
        sending = threading.Event()

        def send(stream, *args):
            sending.set()
            for _ in range(10):
                stream.send(dict(text="x" * 200_000))

        def serve(*args):
            remote_ssh.once([sys.executable, "-c", "import time; time.sleep(8)"], send)

        def watch(*args, done):
            self.assertTrue(sending.wait(2))
            self.assertFalse(done())

        with patch.object(remote_ssh, "dial", serve), patch.object(eng.dash, "watch_screen", watch):
            began = time.monotonic()
            self.command()
        self.assertLess(time.monotonic() - began, 3)
