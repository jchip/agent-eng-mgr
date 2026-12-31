"""Only disposable runners, teams and processes started here."""
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys

from private_processes import born
from private_supervisor import PrivateSupervisor, records
from test_supervisor import Supervised


class Ownership(Supervised):
    def test_normal_stop_and_replacement_are_recorded(self):
        front = self.start()
        pid = self.workers()[0]
        self.assertEqual(self.supervision.running()["_engine"], pid)
        os.kill(pid, signal.SIGKILL)
        self.until(lambda: len(self.workers()) == 2)
        rows = list(records(self.supervision.root / "open"))
        self.assertCountEqual([r[0] for r in rows], ["_supervisor", "_engine", "_engine"])
        self.assertEqual({r[2] for r in rows if r[0] == "_engine"}, set(self.workers()))
        self.stop()
        self.assertEqual(front.wait(timeout=8), 0)
        self.supervision.close()
        self.assertTrue(all(born(pid) != birth for _, _, pid, birth in rows))

    def test_close_reports_and_stops_a_leak(self):
        self.start()
        rows = list(records(self.supervision.root / "open"))
        with self.assertRaisesRegex(RuntimeError, "left running"):
            self.supervision.close()
        self.assertTrue(all(born(pid) != birth for _, _, pid, birth in rows))

    def test_bad_ambient_path_is_ignored_and_failed_fixture_write_prevents_start(self):
        before = os.environ.copy()
        other = PrivateSupervisor(self.team)
        self.addCleanup(other.close)
        self.assertEqual(dict(os.environ), before)
        (other.root / "pending").rmdir()
        front = subprocess.run([sys.executable, self.program, "run", "--dir", self.team],
                               env=other.env(), capture_output=True, timeout=8)
        self.assertNotEqual(front.returncode, 0)
        self.assertIn("private launch failed", Path(self.team, "loop.log").read_text())
        self.assertFalse(self.workers())
        self.assertTrue(self.unlocked())
        # A bad setting from outside the test has no effect on the actual CLI.
        with subprocess.Popen([sys.executable, self.program, "run", "--dir", self.team],
                              env=dict(self.supervision.env(), AEM_TEST_SUPERVISOR_LEDGER=self.dir),
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL) as normal:
            try:
                self.until(self.workers)
            finally:
                self.reap(normal)
        self.assertTrue(self.unlocked())

    def test_stale_birth_wrong_team_and_wrong_pid_are_ignored(self):
        dummy = Path(self.dir, "dummy.py")
        dummy.write_text("import time; time.sleep(45)")
        children = []
        for fault in ("birth", "team", "role", "pid"):
            team = str(Path(self.team).resolve())
            p = subprocess.Popen([sys.executable, dummy, "_engine", team])
            children.append(p)
            self.addCleanup(self.reap, p)
            row = ["_engine", team, p.pid, self.until(lambda: born(p.pid))]
            if fault == "birth":
                row[3] = [0, 0]
            elif fault == "team":
                row[1] = self.dir
            elif fault == "role":
                row[0] = "_supervisor"
            (self.supervision.root / "open" / ("0" if fault == "pid" else str(p.pid))).write_text(json.dumps(row))
        self.supervision.close()
        self.assertTrue(all(child.poll() is None for child in children))

    def runner(self, script, *args):
        runner = subprocess.Popen([sys.executable, "-c", script, *args], cwd=Path(__file__).parent,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(runner.stdin.close)
        self.addCleanup(runner.stdout.close)
        self.addCleanup(self.reap, runner)
        self.assertTrue(select.select([runner.stdout], [], [], 14)[0])
        result = json.loads(runner.stdout.readline())
        runner.kill()
        runner.wait(timeout=5)
        return result

    def test_runner_loss_before_registration_denies_the_late_child(self):
        # Hold the detached child between Popen and its actual interpreter startup.
        gate = Path(self.dir, "go")
        marker = Path(self.dir, "ran")
        program = Path(self.dir, "child.py")
        program.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
        delay = """import os, pathlib, sys, time
end = time.monotonic() + 12
while not pathlib.Path(sys.argv[1]).exists():
    if time.monotonic() >= end: sys.exit(1)
    time.sleep(.02)
os.execv(sys.executable, [sys.executable, *sys.argv[2:]])
"""
        root, pid, birth = self.runner("""
import json, subprocess, sys
from private_supervisor import PrivateSupervisor, born
team, delay, gate, program = sys.argv[1:]
owner = PrivateSupervisor(team)
child = subprocess.Popen([sys.executable, "-c", delay, gate, program, "_supervisor", team, "1", "2", "3"],
                         env=owner.env(), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print(json.dumps([str(owner.root), child.pid, born(child.pid)]), flush=True)
sys.stdin.readline()
""", self.team, delay, gate, program)
        self.until(lambda: Path(root, "closed").exists())
        self.assertTrue(birth)
        self.assertEqual(born(pid), birth)
        gate.touch()
        self.until(lambda: born(pid) != birth)
        self.assertFalse(marker.exists())

    def test_killed_runner_reaps_a_stopped_engine_and_leaves_the_other_team(self):
        other = self.new_team("other")
        os.environ["ENG_DIR"] = self.team
        front = self.start()
        foreign = list(records(self.supervision.root / "open"))
        self.assertEqual(len(foreign), 2)
        rows, socket = self.runner("""
import json, os, signal, sys, time
from pathlib import Path
from private_supervisor import PrivateSupervisor, born, records
from private_tmux import PrivateTmux
team, program = sys.argv[1:]
owner = PrivateSupervisor(team)
server = PrivateTmux(env={"PYTHONPATH": owner.path})
server.run("new-session", "-d", sys.executable, str(Path("fake_member.py").resolve()), "lead")
server.run("new-window", "-d", sys.executable, program, "run", "--dir", team)
end = time.monotonic() + 10
while time.monotonic() < end:
    rows = {kind: [pid, birth] for kind, _, pid, birth in records(owner.root / "open")}
    rows.update({name: [pid, birth] for pid, birth, name in server.ledger.alive()})
    if {"_supervisor", "_engine", "tmux server", "fake_member.py lead"} <= rows.keys():
        pid, birth = rows["_engine"]
        assert born(pid) == birth
        os.kill(pid, signal.SIGSTOP)
        print(json.dumps([rows, server.socket]), flush=True)
        sys.stdin.readline()
        break
    time.sleep(.05)
""", other, self.program)
        self.until(lambda: all(born(pid) != birth for pid, birth in rows.values()))
        self.assertFalse(Path(socket).exists())
        self.assertIsNone(front.poll())
        self.assertTrue(all(born(pid) == birth for _, _, pid, birth in foreign))
