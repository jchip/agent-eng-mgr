"""Stop, immediate restart and honest status, with real processes, temporary teams and private terminals."""
import fcntl
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from private_tmux import PrivateTmux
from test_eng import ROOT, eng
from test_supervisor import Supervised
from engine import supervisor


class Restart(Supervised):
    def process(self):
        return eng.status()["loop"]["process"]

    def log(self):
        return Path(self.team, "loop.log").read_text()

    def slow_stop(self):
        """The engine can't answer TERM, so the old loop needs its whole grace time."""
        os.kill(self.workers()[-1], signal.SIGSTOP)
        began = time.monotonic()
        result = self.cli("--stop")
        self.assertEqual((result.returncode, result.stdout), (0, "loop stop requested\n"))
        self.assertLess(time.monotonic() - began, 2, "--stop must stay asynchronous")
        self.assertFalse(self.unlocked())
        self.assertEqual(self.process()["state"], "stopping")

    def shell(self):
        """A window with an interactive shell, as a person has it."""
        server = PrivateTmux(socket=self.socket, env={"PYTHONPATH": self.supervision.path})
        self.addCleanup(server.close)
        tmux = server.run
        tmux("new-session", "-d", "-s", "sample", "-x", "150", "-y", "40", "env", "PS1=ready> ", "/bin/sh", "-i")
        self.until(lambda: "ready>" in tmux("capture-pane", "-pt", "sample"))
        return tmux

    def check_adapter_rejoined(self, old):
        def replacement():
            current = eng.status()["embedded"]
            if current["generation"] != old["generation"] and current["state"] == "connected":
                return current

        current = self.until(replacement)
        self.assertEqual(old["id"], current["id"])
        self.assertEqual(old["members"].keys(), current["members"].keys())

    def test_stop_then_start_in_an_interactive_shell(self):
        tmux = self.shell()
        run = shlex.join([sys.executable, self.program, "run", "--dir", self.team])
        first = self.start()
        old = self.process()
        adapter = eng.status()["embedded"]
        self.assertEqual(old["state"], "running")
        os.kill(self.workers()[-1], signal.SIGSTOP)
        tmux("send-keys", "-t", "sample", f"{run} --stop && {run}", "Enter")
        self.until(lambda: len(self.workers()) == 2)
        self.assertEqual(first.wait(timeout=8), 0)
        now = self.until(lambda: self.process()["state"] == "running" and self.process())
        self.assertNotEqual(now["pid"], old["pid"])
        self.check_adapter_rejoined(adapter)
        self.assertNotIn("LOOP FAILED", self.log())

    def test_one_of_two_starts_wins(self):
        self.start()
        self.slow_stop()
        fronts = [subprocess.Popen([sys.executable, self.program, "run", "--dir", self.team], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                   env=self.supervision.env()) for _ in range(2)]
        for front in fronts:
            self.addCleanup(front.stderr.close)
            self.addCleanup(self.reap, front)
        self.until(lambda: any(front.poll() is not None for front in fronts))
        lost, = [front for front in fronts if front.poll() is not None]
        self.assertEqual(lost.returncode, 1)
        self.assertIn("runs already", lost.stderr.read())
        self.until(lambda: len(self.workers()) == 2)
        self.assertEqual(self.process()["state"], "running")
        self.assertIn("LOOP FAILED the loop of this team runs already", self.log())

    def test_the_wait_for_a_stopping_loop_is_bounded(self):
        with supervisor.team_lock(self.team) as lock:
            lock.write(b"supervisor sample\nstop sample\n")
            for wait in (supervisor.team_lock, supervisor.settle):
                began = time.monotonic()
                with self.subTest(wait=wait.__name__), self.assertRaisesRegex(eng.No, "still stopping after 0.5s"):
                    wait(self.team, .5)
                self.assertTrue(.5 <= time.monotonic() - began < 2)
            lock.truncate(0)
            lock.write(b"supervisor sample\n")
            began = time.monotonic()
            supervisor.settle(self.team)
            with self.assertRaisesRegex(eng.No, "runs already"):
                supervisor.team_lock(self.team)
            self.assertLess(time.monotonic() - began, 2, "a loop that nobody stopped is refused at once")

    def test_a_status_check_does_not_refuse_a_start(self):
        with open(Path(self.team, "loop.lock"), "w+b") as probe:
            fcntl.flock(probe, fcntl.LOCK_SH)
            timer = threading.Timer(.1, fcntl.flock, (probe, fcntl.LOCK_UN))
            timer.start()
            self.addCleanup(timer.join)
            supervisor.team_lock(self.team).close()

    def test_an_interrupted_loop_says_that_it_is_stopping(self):
        front = self.start()
        os.kill(self.workers()[-1], signal.SIGSTOP)
        front.send_signal(signal.SIGINT)
        self.until(lambda: self.process()["state"] == "stopping")
        self.start()
        self.until(lambda: len(self.workers()) == 2)
        self.assertEqual(front.wait(timeout=8), 0)

    def test_a_recent_round_without_a_process_is_not_live(self):
        with eng.data() as db:
            eng.loop.value(db, "mode", "live")
            eng.loop.value(db, "beat", time.time())
        Path(self.team, "loop.lock").write_text("supervisor " + "a" * 32 + "\n")
        status = eng.status()
        self.assertEqual(status["loop"]["process"], {"state": "stopped"})
        self.assertIn("loop not running (mode live), last round", eng.screen(status))
        with supervisor.team_lock(self.team) as lock:
            lock.write(b"supervisor " + b"a" * 32 + b"\n")      # held, but no process carries this token
            self.assertEqual(self.process(), {"state": "unverified"})
            self.assertIn("loop process unverified (mode live)", eng.screen(eng.status()))

    def test_status_names_the_supervisor_that_runs_now(self):
        self.start()
        status = eng.status()
        pid = status["loop"]["process"]["pid"]
        command = subprocess.run(["ps", "-ww", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        self.assertIn(" _supervisor " + os.path.realpath(self.team), command)
        self.assertIn(f"loop dry (pid {pid}), last round", eng.screen(status))

    def test_a_start_that_fails_before_the_supervisor_leaves_its_reason(self):
        config = Path(self.team, "team.json")
        good = config.read_text()
        config.write_text("{")
        result = self.cli()
        config.write_text(good)
        self.assertEqual(result.returncode, 1)
        reason = eng.status()["loop"]["failure"]["reason"]
        self.assertIn(reason, " ".join(result.stderr.split()))
        self.assertIn("LOOP FAILED " + reason, self.log())
        self.assertRegex(eng.screen(eng.status()), r"loop failed \S+: " + r"\S")

    def test_an_engine_that_fails_at_startup_leaves_its_reason_until_a_round(self):
        broken = Path(self.dir, "broken.py")
        broken.write_text("import runpy, sys\n"
                          f"sys.path.insert(0, {str(Path(ROOT, 'eng'))!r})\n"
                          "import loop\n"
                          "def fail(**_): raise OSError('sample startup fault')\n"
                          "loop.run = fail\n"
                          "from engine import supervisor\n"
                          "real = supervisor.supervise\n"
                          "supervisor.supervise = lambda folder, _, *rest: real(folder, __file__, *rest)\n"
                          f"runpy.run_path({self.program!r}, run_name='__main__')\n")
        real, self.program = self.program, str(broken)
        code = ("import sys; from contextlib import nullcontext; from engine import supervisor; "
                "supervisor.run(sys.argv[1], sys.argv[2], nullcontext)")
        front = subprocess.Popen([sys.executable, "-c", code, self.team, self.program], stdin=subprocess.DEVNULL,
                                 env=self.supervision.env())
        self.addCleanup(self.reap, front)
        self.addCleanup(self.stop)
        why = self.until(lambda: eng.status()["loop"].get("failure"))
        self.assertEqual(why["reason"], "OSError: sample startup fault")
        self.assertIn("LOOP FAILED OSError: sample startup fault", self.log())
        self.assertNotIn("LOOP FAILED engine exited", self.log())
        self.program = real
        self.stop()
        self.assertEqual(eng.status()["loop"]["process"], {"state": "stopped"})
        self.start()
        self.assertNotIn("failure", eng.status()["loop"])

    def test_an_engine_that_dies_without_a_word_is_still_reported(self):
        front = self.start()
        with patch("time.time", return_value=0):
            supervisor.failed(self.team, "an old reason")
        adapter = eng.status()["embedded"]
        os.kill(self.workers()[0], signal.SIGKILL)
        self.check_adapter_rejoined(adapter)
        self.until(lambda: "LOOP FAILED engine was killed by signal 9" in self.log())
        self.assertIsNone(front.poll())
