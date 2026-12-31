"""Only servers and runners made here. No default socket or process table searches."""
import json
import os
from pathlib import Path
import select
import shlex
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
from private_processes import FAKE, Ledger
from private_tmux import PrivateTmux, _reap, _stop


class Fixture(unittest.TestCase):
    def identity(self, pid):
        birth = process_started(pid)
        self.assertIsNotNone(birth)
        return pid, birth

    def identity_or_none(self, pid):
        return pid, process_started(pid) or "ended"

    def gone(self, *identities):
        end = time.monotonic() + 4
        for pid, birth in identities:
            while process_started(pid) == birth:
                self.assertLess(time.monotonic(), end, f"fixture process {pid} still lives")
                time.sleep(.02)

    def check_server(self, server):
        self.assertEqual(server.run("display-message", "-p", "#{pid} #{start_time}").strip(),
                         f"{server.pid} {server.started}")


class Ownership(Fixture):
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


class OwnPath(Fixture):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "own")

    def outside(self, *args, check=True):
        """What a test or the code under test runs itself, without the helper."""
        env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        return subprocess.run(["tmux", "-S", self.path, *args], env=env, check=check, capture_output=True,
                              text=True, timeout=5).stdout.strip()

    def start_outside(self):
        self.outside("-f", os.devnull, "new-session", "-d", "cat")
        return self.identity(int(self.outside("display-message", "-p", "#{pid}")))


class Extended(OwnPath):
    """An explicit socket, environment and config, and a replaced server."""

    def test_explicit_socket_keeps_its_folder(self):
        with PrivateTmux(socket=self.path) as server:
            self.assertEqual(server.socket, self.path)
            child = self.identity(server.pid)
            self.check_server(server)
        self.gone(child)
        self.assertEqual(os.listdir(self.dir), [])

    def test_only_free_paths_in_owned_temporary_folders(self):
        user = f"/tmp/tmux-{os.getuid()}/sample"
        shared = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, shared)
        os.chmod(shared, 0o755)
        link = os.path.join(self.dir, "link")
        os.symlink(os.path.expanduser("~"), link)
        for path in (user, os.path.expanduser("~/sample"), os.path.join(tempfile.gettempdir(), "sample"),
                     os.path.join(shared, "own"), os.path.join(link, "own")):
            with self.subTest(path=path), patch("private_tmux.subprocess.Popen", side_effect=AssertionError("started")):
                with self.assertRaisesRegex(ValueError, "not in an owned temporary folder"):
                    PrivateTmux(socket=path)
                with self.assertRaisesRegex(ValueError, "not in an owned temporary folder"):
                    PrivateTmux(env={"HOME": path})
                with self.assertRaisesRegex(ValueError, "not in an owned temporary folder"):
                    PrivateTmux(config=path)
        with PrivateTmux(socket=self.path) as server:
            with self.assertRaisesRegex(ValueError, "exists already"):
                PrivateTmux(socket=self.path)
            self.check_server(server)

    def test_environment_and_config_are_explicit(self):
        config = Path(self.dir, "conf")
        config.write_text("set -g base-index 7\n")
        def shown(server, name):
            server.run("new-session", "-d", "-s", name, f'echo "$HOME|$ZDOTDIR|$SAMPLE|${{GONE-unset}}" > {self.dir}/{name}; exec cat')
            out = Path(self.dir, name)
            end = time.monotonic() + 4
            while not out.exists() or not out.read_text():
                self.assertLess(time.monotonic(), end)
                time.sleep(.02)
            return out.read_text().strip().split("|")
        with patch.dict(os.environ, SAMPLE="outer", GONE="outer"):
            with PrivateTmux(env={"HOME": self.dir, "SAMPLE": 5, "GONE": None}, config=config) as server:
                home, dots, sample, gone = shown(server, "first")
                self.assertEqual((home, sample, gone), (self.dir, "5", "unset"))
                self.assertNotIn(dots, ("", self.dir, os.environ.get("ZDOTDIR"), os.path.expanduser("~")))
                self.assertEqual(server.run("list-windows", "-t", "first", "-F", "#{window_index}").strip(), "7")
            with PrivateTmux() as server:
                home, _, sample, gone = shown(server, "second")
                self.assertNotEqual(home, os.path.expanduser("~"))
                self.assertEqual((sample, gone), ("outer", "outer"))
                self.assertEqual(server.run("list-windows", "-t", "second", "-F", "#{window_index}").strip(), "0")

    def test_restart_replaces_the_server_on_the_same_path(self):
        with PrivateTmux(socket=self.path, env={"SAMPLE": "kept"}) as server:
            for ended_by_the_test in (False, True):
                with self.subTest(ended_by_the_test=ended_by_the_test):
                    old, server_pid = self.identity(server.pid), server.pid
                    server.run("new-session", "-d", "-s", "sample", "cat")
                    if ended_by_the_test:
                        self.outside("kill-server")
                    server.restart()
                    self.assertNotEqual(server.pid, server_pid)
                    self.gone(old)
                    self.check_server(server)
                    self.assertNotIn("sample", server.run("list-sessions"))
                    self.assertIn("SAMPLE=kept", server.run("show-environment", "-g", "SAMPLE"))
            last = self.identity(server.pid)
        self.gone(last)

    def test_a_path_that_another_server_took_is_refused(self):
        for action in ("restart", "close"):
            with self.subTest(action=action):
                server = PrivateTmux(socket=self.path)
                first = self.identity(server.pid)
                self.outside("kill-server")
                self.gone(first)
                other = self.start_outside()
                try:
                    if action == "restart":
                        with self.assertRaisesRegex(RuntimeError, "failed to start"):
                            server.restart()
                    with self.assertRaisesRegex(RuntimeError, f"{self.id()}: .*socket replaced"):
                        server.close()
                    self.assertEqual(self.identity(other[0]), other)
                finally:
                    self.outside("kill-server")
                self.gone(other)
                os.unlink(self.path)


class StartedByOthers(OwnPath):
    """The code under test runs tmux from its PATH. The watcher starts that server as its own child."""

    def expect(self, real=None):
        """real: the folder of a tmux to use in place of the installed one, also behind the launcher."""
        with patch.dict(os.environ, PATH=os.pathsep.join(filter(None, [real, os.environ["PATH"]]))):
            server = PrivateTmux(socket=self.path, start=False)
        path = patch.dict(os.environ, PATH=server.bin + os.pathsep + os.environ["PATH"])
        path.start()
        self.addCleanup(path.stop)
        return server

    def parent(self, pid):
        return int(subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, check=True).stdout)

    def test_the_server_is_a_child_of_the_watcher_with_the_callers_settings(self):
        config = Path(self.dir, "conf")
        config.write_text("set -g base-index 7\n")
        with self.expect() as server:
            self.assertFalse(os.path.lexists(self.path))    # the code under test still finds no server
            self.assertEqual(self.outside("has-session", check=False), "")
            with patch.dict(os.environ, SAMPLE="caller"):
                self.outside("-f", str(config), "new-session", "-d", "-s", "first", "cat")
            pid = int(self.outside("display-message", "-p", "#{pid}"))
            self.assertEqual(self.parent(pid), server._watch.pid)
            self.assertEqual(self.outside("show-environment", "-g", "SAMPLE"), "SAMPLE=caller")
            self.assertEqual(self.outside("list-windows", "-F", "#{window_index}"), "7")
            self.outside("new-session", "-d", "-s", "second", "cat")
            self.assertEqual(self.outside("display-message", "-p", "#{pid}"), str(pid))
            child = self.identity(pid)
        self.gone(child)
        self.assertEqual(sorted(os.listdir(self.dir)), ["conf", "own.bin"])

    def test_replacement_and_exit_with_the_last_session(self):
        with self.expect():
            first = self.start_outside()
            self.outside("kill-server")
            second = self.start_outside()           # at once, as the code under test may do
            self.assertNotEqual(first, second)
            self.gone(first)
            self.outside("kill-session")
            self.gone(second)
            third = self.start_outside()
        self.gone(third)

    def test_a_failed_launch_is_the_callers_failure(self):
        with self.expect():
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                self.outside("new-session", "-d", "-x", "wide", "cat")      # this one also starts the server
            self.assertIn("width", failed.exception.stderr)
            self.start_outside()
            with self.assertRaises(subprocess.CalledProcessError) as failed:
                self.outside("new-session", "-d", "-s", "0", "cat")
            self.assertIn("duplicate session", failed.exception.stderr)

    def test_a_server_without_a_launch_record_is_never_touched(self):
        """It answers on the reserved path, and that is its only link to the fixture."""
        path = os.environ["PATH"]
        for launched_before in (False, True):
            with self.subTest(launched_before=launched_before):
                server = self.expect()
                if launched_before:
                    first = self.start_outside()
                    self.outside("kill-server")
                    self.gone(first)
                with patch.dict(os.environ, PATH=path):     # around the launcher
                    other = self.start_outside()
                try:
                    with self.assertRaises(subprocess.CalledProcessError) as refused:
                        self.outside("new-session", "-d", "cat")
                    self.assertIn("this fixture did not start", refused.exception.stderr)
                    with self.assertRaisesRegex(RuntimeError, "without a launch record|another server or file is on the path"):
                        server.close()
                    self.assertEqual(self.identity(other[0]), other)
                    self.assertEqual(self.outside("display-message", "-p", "#{pid}"), str(other[0]))
                finally:
                    self.outside("kill-server")
                self.gone(other)
                os.unlink(self.path)
                shutil.rmtree(self.path + ".bin")

    def test_a_server_that_ends_after_the_watchers_answer_is_not_replaced(self):
        """The tmux behind the launcher stops before new-session, which is just after the answer."""
        real, fake = shutil.which("tmux"), Path(self.dir, "fake")
        fake.mkdir()
        paused, go = Path(self.dir, "paused"), Path(self.dir, "go")
        Path(fake, "tmux").write_text(f"""#!/bin/sh
case " $* " in *" new-session "*) : > '{paused}'; until [ -e '{go}' ]; do sleep .02; done;; esac
exec '{real}' "$@"
""")
        Path(fake, "tmux").chmod(0o700)
        server = self.expect(str(fake))
        self.addCleanup(server.close)
        tmux = [real, "-N", "-S", self.path]
        for running, end in ((False, "kill-server"), (True, "kill-server"), (False, "KILL"), (True, "KILL")):
            with self.subTest(running=running, end=end):
                if running:
                    go.touch()
                    self.start_outside()
                    go.unlink()
                paused.unlink(missing_ok=True)
                with subprocess.Popen([Path(server.bin, "tmux"), "-S", self.path, "-f", os.devnull, "new-session", "-d", "cat"],
                                      stderr=subprocess.PIPE, text=True) as launch:
                    until = time.monotonic() + 5
                    while not paused.exists():
                        self.assertLess(time.monotonic(), until, "the launcher never reached tmux")
                        time.sleep(.02)
                    owned = self.identity(int(subprocess.run([*tmux, "display-message", "-p", "#{pid}"], check=True,
                                                             capture_output=True, text=True).stdout))
                    if end == "KILL":
                        os.kill(owned[0], signal.SIGKILL)
                    else:
                        subprocess.run([*tmux, "kill-server"], check=True)
                    self.gone(owned)
                    before = sorted(os.listdir(self.dir)), os.lstat(self.path).st_ino, os.lstat(self.path).st_mtime_ns
                    go.touch()
                    error = launch.communicate(timeout=8)[1]
                self.assertNotEqual(launch.returncode, 0)
                self.assertRegex(error, "no server running|error connecting|server exited")
                go.unlink()
                self.assertEqual((sorted(os.listdir(self.dir)), os.lstat(self.path).st_ino, os.lstat(self.path).st_mtime_ns), before)
                self.assertNotEqual(subprocess.run([*tmux, "list-sessions"], capture_output=True).returncode, 0)
        go.touch()
        self.assertEqual(self.parent(self.start_outside()[0]), server._watch.pid)     # the next start is owned again

    def test_no_spelling_of_a_command_or_path_starts_an_unowned_server(self):
        with self.expect() as server:
            tmux, other = str(Path(server.bin, "tmux")), os.path.join(os.path.realpath(self.dir), "own")
            for args in (["-S", self.path, "attach"], ["-S", self.path], ["-S", other, "attach"], ["-S" + self.path, "attach"],
                         ["-2uS", self.path], ["-S", self.path, "-N", "new-session", "-d", "cat"]):
                with self.subTest(args=args):
                    result = subprocess.run([tmux, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(os.path.lexists(self.path))
            for args in (["-S", self.path, "new-s"], ["-S", other, "new"], ["-S" + self.path, "new-session"], ["-2uS", self.path, "new-sess"]):
                with self.subTest(args=args):
                    subprocess.run([tmux, *args, "-d", "cat"], check=True, timeout=8)
                    pid = int(self.outside("display-message", "-p", "#{pid}"))
                    self.assertEqual(self.parent(pid), server._watch.pid)
                    child = self.identity(pid)
                    self.outside("kill-server")
                    self.gone(child)
                    os.unlink(self.path)

    def test_other_sockets_go_to_the_real_tmux(self):
        with PrivateTmux() as other, self.expect():
            env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
            subprocess.run(["tmux", "-S", other.socket, "new-session", "-d", "-s", "sample", "cat"], env=env, check=True, timeout=5)
            self.assertIn("sample", other.run("list-sessions"))
            self.assertFalse(os.path.lexists(self.path))

    def test_runner_killed_before_and_after_the_launch(self):
        program = """
from private_tmux import PrivateTmux
import os, subprocess, sys, time
server = PrivateTmux(socket=sys.argv[1], start=False)
os.environ["PATH"] = server.bin + os.pathsep + os.environ["PATH"]
start = ["tmux", "-S", sys.argv[1], "-f", os.devnull, "new-session", "-d", "cat"]
if sys.argv[2] == "after":
    subprocess.run(start, check=True)
else:
    subprocess.Popen(["/bin/sh", "-c", 'sleep 1.5; "$@" 2>/dev/null; echo $? > "$0"', sys.argv[1] + ".status", *start])
print(server._watch.pid, flush=True)
time.sleep(12)
"""
        for when in ("before", "after"):
            with self.subTest(when=when), subprocess.Popen(
                    [sys.executable, "-c", program, self.path, when], cwd=Path(ROOT, "tests"), stdout=subprocess.PIPE, text=True) as runner:
                try:
                    self.assertTrue(select.select([runner.stdout], [], [], 7)[0])
                    owned = [self.identity(int(runner.stdout.readline()))]
                    if when == "after":
                        owned.append(self.identity(int(self.outside("display-message", "-p", "#{pid}"))))
                finally:
                    runner.kill()
                    runner.wait(timeout=3)
                self.gone(*owned)
                if when == "before":        # nobody is left to own it, so the late launch must fail
                    status, end = Path(self.path + ".status"), time.monotonic() + 5
                    while not status.exists() or not status.read_text():
                        self.assertLess(time.monotonic(), end)
                        time.sleep(.02)
                    self.assertNotEqual(status.read_text(), "0\n")
                self.assertFalse(os.path.lexists(self.path))
                shutil.rmtree(self.path + ".bin")


SURVIVOR = """import os, signal, sys, time
for sig in (signal.SIGHUP, signal.SIGTERM): signal.signal(sig, signal.SIG_IGN)
with open(sys.argv[1], "w") as f: f.write(str(os.getpid()))
os.rename(sys.argv[1], sys.argv[1] + ".pid")
time.sleep(20)
"""


class StandIns(OwnPath):
    """fixture.py and fake_member.py below an owned server. The survivor ignores HUP and TERM."""

    def setUp(self):
        super().setUp()
        self.script = self.write("fixture.py")

    def write(self, name):
        path = Path(os.path.realpath(self.dir), name)
        path.parent.mkdir(exist_ok=True)
        path.write_text(SURVIVOR)
        return str(path)

    def ready(self, name):
        path, end = Path(self.dir, name + ".pid"), time.monotonic() + 5
        while not path.exists():
            self.assertLess(time.monotonic(), end, f"{name} did not start")
            time.sleep(.02)
        return self.identity(int(path.read_text()))

    def command(self, name, script=None):
        return [sys.executable, script or self.script, os.path.join(self.dir, name)]

    def recorded(self, server, count):
        end = time.monotonic() + 4
        while len(rows := [row for row in server.ledger.alive() if row[2] != "tmux server"]) < count:
            self.assertLess(time.monotonic(), end, "no record of the stand-in")
            time.sleep(.02)
        return rows

    def test_a_survivor_is_named_and_ended(self):
        server = PrivateTmux(socket=self.path)
        server.run("new-session", "-d", *self.command("direct"))
        server.run("new-window", "-d", "/bin/sh", "-c", shlex.join(self.command("below")) + "; true")
        direct, below = self.ready("direct"), self.ready("below")
        with self.assertRaisesRegex(RuntimeError, f"{self.id()}: outlived the tmux server") as failed:
            server.close()
        for pid, _ in (direct, below):
            self.assertIn(f"(pid {pid})", str(failed.exception))
        self.gone(direct, below)

    def test_a_fake_member_is_recorded_and_ends_with_its_server(self):
        with PrivateTmux(socket=self.path) as server:
            server.run("new-session", "-d", "-e", f"HOME={self.dir}", sys.executable, FAKE, "ada")
            (pid, birth, name), = self.recorded(server, 1)
            self.assertEqual(name, "fake_member.py ada")
        self.gone((pid, birth))

    def test_no_other_process_is_touched(self):
        """Another script below the server, and the same script outside of it."""
        other = self.write("other.py")
        server = PrivateTmux(socket=self.path)
        server.run("new-session", "-d", *self.command("other", other))
        unrelated = subprocess.Popen(self.command("unrelated"))
        try:
            below, outside = self.ready("other"), self.ready("unrelated")
            server.close()
            self.assertEqual((self.identity(below[0]), self.identity(outside[0])), (below, outside))
            self.assertEqual(server.ledger.alive(), [])
        finally:
            unrelated.kill()
            unrelated.wait()
            if process_started(below[0]) == below[1]:
                os.kill(below[0], signal.SIGKILL)
        self.gone(below)

    def test_a_reused_process_id_is_never_signalled(self):
        with subprocess.Popen(["sleep", "20"]) as other, tempfile.TemporaryFile() as records:
            try:
                pid, birth = self.identity(other.pid)
                os.write(records.fileno(), json.dumps([pid, [birth[0] - 1, *birth[1:]], "fixture.py"]).encode() + b"\n")
                with patch("private_processes.os.kill", side_effect=AssertionError("signalled")):
                    self.assertEqual(Ledger(records.fileno()).end(wait=0), [])
                self.assertIsNone(other.poll())
            finally:
                other.kill()

    def test_runner_killed_with_a_survivor(self):
        program = """
from private_tmux import PrivateTmux
import sys, time
server = PrivateTmux(socket=sys.argv[1])
server.run("new-session", "-d", *sys.argv[2:])
print(server.pid, flush=True)
time.sleep(12)
"""
        with subprocess.Popen([sys.executable, "-c", program, self.path, *self.command("lost")], cwd=Path(ROOT, "tests"),
                              stdout=subprocess.PIPE, text=True) as runner:
            try:
                self.assertTrue(select.select([runner.stdout], [], [], 7)[0])
                owned = self.identity(int(runner.stdout.readline())), self.ready("lost")
            finally:
                runner.kill()
                runner.wait(timeout=3)
        self.gone(*owned)

    def test_a_killed_watcher_leaves_its_records(self):
        server = PrivateTmux(socket=self.path)
        server.run("new-session", "-d", *self.command("left"))
        owned = self.identity(server.pid), self.ready("left")
        self.recorded(server, 1)
        server._watch.kill()
        with self.assertRaisesRegex(RuntimeError, "watcher failed; ended tmux server .*fixture.py"):
            server.close()
        self.gone(*owned)


class SuiteEnd(OwnPath):
    """Real unittest runs of made-up modules. The module that leaks fails, with the name of the test."""

    def suite(self, body, *, more=""):
        Path(self.dir, "test_sample.py").write_text(
            "import os, subprocess, unittest\nfrom private_tmux import PrivateTmux\n" + more
            + "class Sample(unittest.TestCase):\n    def test_it(self):\n"
            + "".join(f"        {line}\n" for line in body.splitlines()))
        Path(self.dir, "test_zlast.py").write_text("import unittest\nclass Last(unittest.TestCase):\n    def test_ok(self): pass\n")
        env = dict(os.environ, PYTHONPATH=str(Path(ROOT, "tests")), OWN=self.path)
        return subprocess.run([sys.executable, "-m", "unittest", "test_sample", "test_zlast"], cwd=self.dir, env=env,
                              capture_output=True, text=True, timeout=25)

    def test_a_clean_module_passes_and_keeps_its_own_teardown(self):
        result = self.suite("self.addCleanup(PrivateTmux().close)", more="def tearDownModule(): print('own teardown')\n")
        self.assertEqual((result.returncode, result.stdout), (0, "own teardown\n"), result.stderr)

    def test_a_server_that_was_not_closed_is_named_and_ended(self):
        result = self.suite("s = PrivateTmux(socket=os.environ['OWN'])\nprint(s.pid)")
        self.assertEqual(result.returncode, 1)
        self.assertRegex(result.stderr, r"(?s)tearDownModule \(test_sample\).*test_sample\.Sample\.test_it did not close "
                                        rf"its tmux server at {self.path}")
        self.assertIn("Ran 2 tests", result.stderr)
        self.assertFalse(os.path.lexists(self.path))

    def test_a_server_started_on_the_path_after_close_is_named(self):
        with PrivateTmux() as other:
            result = self.suite("PrivateTmux(socket=os.environ['OWN']).close()\n"
                                "subprocess.run(['tmux', '-S', os.environ['OWN'], '-f', '/dev/null', 'new-session', '-d', 'cat'], check=True)")
            left = self.identity(int(self.outside("display-message", "-p", "#{pid}")))
            self.outside("kill-server")
            self.gone(left)
            self.assertEqual(result.returncode, 1)
            self.assertIn(f"test_sample.Sample.test_it left tmux server {left[0]} at {self.path}", result.stderr)
            self.assertNotIn(other.socket, result.stderr)
            self.check_server(other)

    def test_a_stand_in_that_is_left_after_close_is_named(self):
        """The watcher is made to forget its survivor, so only the check at the end can find it."""
        script = Path(os.path.realpath(self.dir), "fixture.py")
        script.write_text(SURVIVOR)
        result = self.suite("from unittest.mock import patch\n"
                            "s = PrivateTmux(socket=os.environ['OWN'])\n"
                            f"s.run('new-session', '-d', {sys.executable!r}, {str(script)!r}, os.environ['OWN'] + 'x')\n"
                            "import time\n"
                            "while len(s.ledger.alive()) < 2: time.sleep(.02)\n"
                            "s._watch.kill()\n"
                            "with patch.object(s.ledger, 'end', return_value=[]):\n"
                            "    try: s.close()\n"
                            "    except RuntimeError: pass")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stderr, r"test_sample\.Sample\.test_it left fixture\.py .*x \(pid \d+\)")
        self.assertRegex(result.stderr, r"test_sample\.Sample\.test_it left tmux server \(pid \d+\)")
        self.gone(self.identity_or_none(int(Path(self.path + "x.pid").read_text())))

    def test_only_allocated_sockets_are_asked(self):
        """A tmux in front of the real one writes down each call."""
        log, fake = Path(self.dir, "log"), Path(self.dir, "bin")
        fake.mkdir()
        Path(fake, "tmux").write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\nexec '{shutil.which('tmux')}' \"$@\"\n")
        Path(fake, "tmux").chmod(0o700)
        with patch.dict(os.environ, PATH=f"{fake}{os.pathsep}{os.environ['PATH']}"):
            self.assertEqual(self.suite("PrivateTmux(socket=os.environ['OWN']).close()\n"
                                        "PrivateTmux(socket=os.environ['OWN'])").returncode, 1)
        calls = log.read_text().splitlines()
        self.assertGreater(len(calls), 2)
        for call in calls:
            self.assertIn(f"-S {self.path}", call)
