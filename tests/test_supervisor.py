"""Real supervised engine processes, with temporary teams and private terminals."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from test_eng import Case, ROOT, eng
from private_supervisor import PrivateSupervisor
from private_tmux import PrivateTmux
from engine import supervisor
import loop


class Supervised(Case):
    def setUp(self):
        super().setUp()
        helper = Path(self.dir, "caffeinate" if sys.platform == "darwin" else "systemd-inhibit")
        helper.write_text(f"#!{sys.executable}\n"
                          "import os, sys, time\n"
                          "if os.path.basename(sys.argv[0]) == 'caffeinate':\n"
                          "    while os.getppid() == int(sys.argv[-1]):\n"
                          "        time.sleep(0.02)\n"
                          "else:\n"
                          "    sys.stdin.buffer.read(1)\n")
        helper.chmod(0o700)
        path = patch.dict(os.environ, PATH=self.dir + os.pathsep + os.environ["PATH"])
        path.start()
        self.addCleanup(path.stop)
        self.program = str(Path(ROOT, "eng", "eng.py"))
        self.pid_file = Path(self.dir, "workers")
        self.socket = Path(self.dir, "server")
        config = eng.team()
        config["meta"]["tmux"] = str(self.socket)
        for member in config["members"].values():
            member.pop("pane", None)
        config["members"]["ada"]["state"] = [sys.executable, "-c",
            "import os,sys\nwith open(sys.argv[1], 'a') as f: print(os.getppid(), file=f)\nprint('idle 0 100')",
            str(self.pid_file)]
        eng.config("lead", json.dumps(config))
        self.supervision = PrivateSupervisor(self.team)
        self.addCleanup(self.supervision.close)
        self.addCleanup(self.stop)

    def cli(self, *args):
        return subprocess.run([sys.executable, self.program, "run", "--dir", self.team, *args],
                              capture_output=True, text=True, timeout=8, env=self.supervision.env())

    def start(self, *, fast=False):
        if fast:
            code = ("import sys; from contextlib import nullcontext; from engine import supervisor; "
                    "supervisor.run(sys.argv[1], sys.argv[2], nullcontext, "
                    "supervisor.Timing(stall=4, poll=.05, grace=.15, retry=.1, max_retry=.2))")
            cmd = [sys.executable, "-c", code, self.team, self.program]
        else:
            cmd = [sys.executable, self.program, "run", "--dir", self.team]
        front = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env=self.supervision.env())
        self.addCleanup(self.reap, front)
        self.until(self.workers)
        self.until(self.beat)
        return front

    def reap(self, front):
        if front.poll() is None:
            front.terminate()
            front.wait(timeout=8)

    def until(self, read):
        deadline = time.monotonic() + 9
        result = read()
        while not result:
            self.assertLess(time.monotonic(), deadline, "the supervised process did not progress")
            time.sleep(0.05)
            result = read()
        return result

    def workers(self):
        if not self.pid_file.exists():
            return []
        return list(dict.fromkeys(map(int, self.pid_file.read_text().splitlines())))

    def beat(self):
        return eng.status()["loop"]["beat"]

    def notices(self):
        with eng.data() as db:
            return eng.col(db, "SELECT text FROM notice WHERE key LIKE 'engine restart %' ORDER BY id")

    def unlocked(self):
        with open(Path(self.team, "loop.lock"), "a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def stop(self):
        result = self.cli("--stop")
        if result.returncode == 0:
            self.until(self.unlocked)


class SupervisedRun(Supervised):
    def test_engine_crash_recovers_and_records_one_lead_notice(self):
        front = self.start()
        before = self.beat()
        os.kill(self.workers()[0], signal.SIGKILL)
        self.until(lambda: len(self.workers()) == 2 and self.beat() > before)
        text, = self.until(self.notices)
        self.assertRegex(text, rf"Engine restarted at \d{{4}}-\d{{2}}-\d{{2}} .*\. Engine was killed by signal {signal.SIGKILL.value}\.")
        self.assertIsNone(front.poll())
        self.assertIn("runs already", self.cli("--rounds", "1").stderr)
        self.assertIn("runs already", self.cli().stderr)
        self.stop()
        self.assertEqual(front.wait(timeout=8), 0)
        self.assertEqual(self.notices(), [text])

    def test_stalled_engine_is_reaped_before_replacement(self):
        front = self.start(fast=True)
        unrelated = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
                                     stdin=subprocess.PIPE)
        self.addCleanup(unrelated.stdin.close)
        self.addCleanup(self.reap, unrelated)
        worker = self.workers()[0]
        os.kill(worker, signal.SIGSTOP)
        self.until(lambda: len(self.workers()) == 2)
        self.assertIn("heartbeat stalled", self.until(self.notices)[0])
        with self.assertRaises(ProcessLookupError):
            os.kill(worker, 0)
        self.assertIsNone(unrelated.poll())
        self.assertIsNone(front.poll())

    def test_interrupt_stops_cleanly_and_leaves_the_lock_available(self):
        front = self.start()
        front.send_signal(signal.SIGINT)
        self.assertEqual(front.wait(timeout=8), 0)
        self.assertTrue(self.unlocked())
        self.assertEqual(self.cli("--rounds", "1").returncode, 0)
        self.assertEqual(self.notices(), [])

    def test_the_team_lock_is_exclusive_before_an_engine_starts(self):
        with supervisor.team_lock(self.team):
            with self.assertRaisesRegex(eng.No, "runs already"):
                with supervisor.team_lock(self.team):
                    self.fail("a second owner acquired the lock")

    def test_replaying_an_unacknowledged_recovery_keeps_one_notice(self):
        def tick(*, lock, progress):
            progress()

        for _ in range(2):
            reader, writer = os.pipe()
            with supervisor.team_lock(self.team) as lock, os.fdopen(reader, "rb") as reply:
                with patch.object(loop, "run", side_effect=tick), patch.object(loop.signal, "signal"):
                    loop.engine_child(os.dup(lock.fileno()), writer, ("sample-recovery", "engine heartbeat stalled"))
                self.assertEqual(reply.read(), b"R")
        self.assertEqual(len(self.notices()), 1)

    def test_engine_survives_window_loss_and_can_still_recover(self):
        server = PrivateTmux(env={"PYTHONPATH": self.supervision.path})
        self.addCleanup(server.close)
        config = eng.team()
        config["meta"]["tmux"] = server.socket
        eng.config("lead", json.dumps(config))
        server.run("new-session", "-d", "-s", "sample", "cat")
        server.run("new-window", "-d", "-t", "sample:", "-n", "loop", sys.executable,
                   self.program, "run", "--dir", self.team)
        worker = self.until(self.workers)[0]
        self.until(self.beat)
        server.run("kill-window", "-t", "sample:loop")
        with eng.data() as db:
            loop.value(db, "mode", "live")
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main(["schedule", "add", "--from", "ada", "--in", "1s", "--message", "after window loss"])

        def delivered():
            with eng.data() as db:
                messages = eng.col(db, "SELECT text FROM message WHERE member = 'ada'")
            return any(text.endswith("after window loss") for text in messages)

        self.until(delivered)
        self.assertEqual(self.workers(), [worker])
        self.assertFalse(self.unlocked())
        os.kill(worker, signal.SIGKILL)
        self.until(lambda: len(self.workers()) == 2)
        self.assertIn("was killed", self.until(self.notices)[0])
        self.stop()
        self.assertTrue(self.unlocked())
