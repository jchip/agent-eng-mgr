"""Only servers and runners made here. No default socket or process table searches."""
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_eng import ROOT
from agents.claude_probe import process_started
from private_tmux import PrivateTmux, _reap, _stop


class Ownership(unittest.TestCase):
    def identity(self, pid):
        birth = process_started(pid)
        self.assertIsNotNone(birth)
        return pid, birth

    def gone(self, *identities):
        end = time.monotonic() + 4
        for pid, birth in identities:
            while process_started(pid) == birth:
                self.assertLess(time.monotonic(), end, f"fixture process {pid} still lives")
                time.sleep(.02)

    def check_server(self, server):
        self.assertEqual(server.run("display-message", "-p", "#{pid} #{start_time}").strip(),
                         f"{server.pid} {server.started}")

    def test_normal_cleanup_reaps_both(self):
        with PrivateTmux() as server:
            parent = self.identity(server._watch.pid)
            child = self.identity(server.pid)
            self.check_server(server)
            server.run("new-session", "-d", "cat")
        self.assertEqual(server._watch.returncode, 0)
        self.gone(child, parent)
        self.assertFalse(Path(server.socket).parent.exists())
        server.close()

    def test_kill_server_failure_is_reported_after_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            wrapper = Path(folder, "tmux")
            wrapper.write_text(f"#!{sys.executable}\nimport os, sys\n"
                               "if 'kill-server' in sys.argv: sys.exit('simulated failure')\n"
                               f"os.execv({shutil.which('tmux')!r}, sys.argv)\n")
            wrapper.chmod(0o700)
            with patch.dict(os.environ, PATH=folder + os.pathsep + os.environ["PATH"]):
                with self.assertRaisesRegex(RuntimeError, "kill-server failed.*simulated failure"):
                    with PrivateTmux() as server:
                        child = self.identity(server.pid)
                        server.run("new-session", "-d", "cat")
            self.gone(child)
            self.assertFalse(Path(server.socket).parent.exists())
            self.assertIsNotNone(server._watch.returncode)

    def test_stale_server_identity_refuses_kill(self):
        with PrivateTmux() as server:
            for pid, start in ((server.pid, server.started + 1), (server.pid + 1, server.started)):
                recorded = Mock(pid=pid)
                recorded.poll.return_value = None
                with self.assertRaisesRegex(RuntimeError, "refused"):
                    _stop(recorded, server.socket, start, server._file)
                self.check_server(server)

    def test_lifetime_is_bounded_even_with_the_owner_alive(self):
        server = PrivateTmux(seconds=.5)
        child = self.identity(server.pid)
        try:
            server._watch.wait(timeout=4)
        finally:
            with self.assertRaisesRegex(RuntimeError, "fixture timed out"):
                server.close()
        self.gone(child)

    def test_fallback_reaps_a_child_ignoring_term_and_never_signals_after_wait(self):
        program = "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready',flush=True); time.sleep(5)"
        with subprocess.Popen([sys.executable, "-c", program], stdout=subprocess.PIPE) as child:
            try:
                self.assertTrue(select.select([child.stdout], [], [], 3)[0])
                self.assertEqual(child.stdout.readline(), b"ready\n")
                _reap(child)
                self.assertEqual(child.returncode, -signal.SIGKILL)
                with patch.object(child, "terminate", side_effect=AssertionError("stale signal")):
                    _reap(child)
            finally:
                if child.poll() is None:
                    child.kill()

    def test_replaced_socket_is_left_alone(self):
        with PrivateTmux() as other:
            other.run("new-session", "-d", "cat")
            with self.assertRaisesRegex(RuntimeError, "socket replaced"):
                with PrivateTmux() as server:
                    child = self.identity(server.pid)
                    path = Path(server.socket)
                    path.unlink()
                    path.symlink_to(other.socket)
                    self.addCleanup(path.parent.rmdir)
                    self.addCleanup(path.unlink)
            self.gone(child)
            self.check_server(other)
            self.assertTrue(path.is_symlink())

    def test_runner_killed_after_socket_loss(self):
        program = """
from private_tmux import PrivateTmux
import json, select, sys
with PrivateTmux() as server:
    server.run("new-session", "-d", "cat")
    print(json.dumps([server.socket, server.pid, server._watch.pid]), flush=True)
    select.select([sys.stdin], [], [], 12)
"""
        with PrivateTmux() as other, subprocess.Popen(
                [sys.executable, "-c", program], cwd=Path(ROOT, "tests"),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as runner:
            try:
                self.assertTrue(select.select([runner.stdout], [], [], 7)[0])
                path, pid, watcher = json.loads(runner.stdout.readline())
                identities = self.identity(pid), self.identity(watcher)
                Path(path).unlink()
            finally:
                runner.kill()
                runner.wait(timeout=3)
            self.gone(*identities)
            self.assertFalse(Path(path).parent.exists())
            self.check_server(other)
