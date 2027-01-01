"""Run the normal supervised engine against one private team and a gated round log read."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
from private_processes import born
from private_supervisor import PrivateSupervisor
from private_tmux import PrivateTmux
from agents import embedded
from domain.timed import Trigger
from engine import supervisor
from engine.progress import reporting
from store.state import value
from store.timed import TimedRepo
from team_resize import _forget
import window
import loop


ENGINE = '''
from functools import partial
from pathlib import Path
import time

import lead_wake
import loop
from engine import log_wait

root = Path({root!r})
read = log_wait.observe
since = time.time() - 600

def note(kind, detail=""):
    with (root / "events").open("a") as out:
        print(kind, detail, file=out)

def observe(*args):
    note("read")
    with (root / "observe").open("rb", buffering=0) as gate:
        gate.read(1)
    return read(*args)

def deliver(cfg, pane, line, before_enter=None, *, seen, agent=None):
    before_enter()
    note("sent", str(line))

scan = loop.scan_log

def stalled(path, *args):
    if path.endswith("stalled.log"):
        note("scan")
        with (root / "scan").open("rb", buffering=0) as gate:
            gate.read(1)
    return scan(path, *args)

loop.scan_log = stalled
loop.run = partial(loop.run, every={every!r})
loop.look = lambda m, seat: dict(state="idle", since=since, used=0, session="sample", name=m["name"])
log_wait.observe = observe
lead_wake.deliver_line = deliver
'''


class ObservationScheduler(Case):
    def start(self, *, stall=10, checks=(), every=.2, source=Path(ROOT, "eng")):
        server = PrivateTmux()
        self.addCleanup(server.close)
        pane = server.run("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "sample", "cat").strip()
        cfg = eng.team()
        cfg["meta"]["tmux"] = server.socket
        cfg["members"] = {"ada": dict(cfg["members"]["ada"], pane=pane)}
        cfg["checks"] = list(checks)
        eng.config("lead", json.dumps(cfg))
        self.add(only=["ada"])
        with eng.data() as db:
            value(db, "tmux", window.server(cfg))
            value(db, "mode", "live")
        root = Path(self.team)
        self.events = root / "events"
        os.mkfifo(root / "observe")
        self.gate = os.open(root / "observe", os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.gate)
        os.mkfifo(root / "scan")
        self.scan_gate = os.open(root / "scan", os.O_RDWR | os.O_NONBLOCK)
        self.addCleanup(os.close, self.scan_gate)
        private = self.private = PrivateSupervisor(self.team)
        self.addCleanup(private.close)
        with (private.root / "sitecustomize.py").open("a") as out:
            out.write('\nif len(sys.argv) == 6 and sys.argv[1] == "_engine":\n')
            out.write("    exec(" + repr(ENGINE.format(root=str(root), every=every)) + ")\n")
        code = ("import sys; from contextlib import nullcontext; from engine import supervisor; "
                "supervisor.run(sys.argv[1], sys.argv[2], nullcontext, "
                f"supervisor.Timing(stall={stall}, poll=.05, grace=2, retry=.1))")
        output = (root / "process.log").open("wb")
        self.addCleanup(output.close)
        front = self.front = subprocess.Popen([sys.executable, "-c", code, self.team, str(source / "eng.py")],
                                              stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                              env=dict(private.env(), HOME=self.dir, PYTHONPATH=os.pathsep.join((str(private.root), str(source)))))
        self.addCleanup(front.wait, timeout=8)
        self.addCleanup(supervisor.request_stop, self.team)
        self.until(lambda: self.rows("read"))

    def rows(self, kind):
        lines = self.events.read_text().splitlines() if self.events.exists() else []
        return [line.partition(" ")[2] for line in lines if line.startswith(kind + " ")]

    def until(self, done):
        end = time.monotonic() + 6
        while not done():
            self.assertLess(time.monotonic(), end, Path(self.team, "process.log").read_text())
            time.sleep(.025)

    def timers(self):
        path = Path(self.team, "monitor.log")
        path.write_text("ready\n")
        with eng.data() as db:
            due = time.time() + 1.3
            repo = TimedRepo(db)
            common = dict(trigger=asdict(Trigger("now", "")), wake="always")
            return due, (
                repo.add("schedule", "timer", "lead", due, dict(common, message="timer due")),
                repo.add("monitor", "sample", "lead", due, dict(common, log=str(path), pos=0, matches=["ready"])),
            )

    def items(self, ids):
        with eng.data() as db:
            return [TimedRepo(db).get(item) for item in ids]

    def test_deadlines_run_during_observation_and_late_result_is_fenced(self):
        self.start()
        engine = self.private.running()["_engine"]
        due, ids = self.timers()
        self.until(lambda: all(item["count"] for item in self.items(ids)))
        items = self.items(ids)
        self.assertEqual([item["count"] for item in items], [1, 1])
        self.assertLess(max(item["last"]["started"] - due for item in items), 1)
        self.assertIn("ready", items[1]["last"]["result"])
        self.assertEqual((self.rows("read"), self.rows("sent")), ([""], []))
        self.assertNotIn("FAILED", Path(self.team, "loop.log").read_text())

        with eng.data() as db:
            _forget(db, "ada")
            before = value(db, "beat")
        os.write(self.gate, b"x")
        self.until(lambda: len(self.rows("read")) == 2)
        with eng.data() as db:
            self.assertEqual(value(db, "beat"), before)
        self.assertEqual(self.rows("sent"), [])

        os.write(self.gate, b"x")
        self.until(lambda: self.rows("sent"))
        self.assertEqual(self.rows("sent"), [loop.line("next", "ada")])
        self.until(lambda: len(self.rows("read")) == 3)
        os.write(self.gate, b"x")
        self.until(lambda: len(self.rows("read")) == 4)
        self.assertEqual(len(self.rows("sent")), 1)
        self.assertEqual([item["count"] for item in self.items(ids)], [1, 1])
        self.assertEqual(self.private.running()["_engine"], engine)

    def stalled_monitor(self):
        path = Path(self.team, "stalled.log")
        path.write_text("ready\n")
        with eng.data() as db:
            return TimedRepo(db).add("monitor", "stalled", "lead", time.time() + .3, dict(
                trigger=asdict(Trigger("now", "")), wake="always", log=str(path), pos=0, matches=["ready"]))

    def test_a_stalled_monitor_holds_back_nothing_else(self):
        self.start()
        no = self.stalled_monitor()
        self.until(lambda: self.rows("scan"))
        due, ids = self.timers()
        self.until(lambda: all(item["count"] for item in self.items(ids)))
        self.assertLess(max(item["last"]["started"] - due for item in self.items(ids)), 1)
        time.sleep(1.2)     # more probes must not start a second read
        self.assertEqual((len(self.rows("scan")), self.items([no])[0]["count"]), (1, 0))
        os.write(self.scan_gate, b"x")
        self.until(lambda: self.items([no])[0]["count"])
        self.assertEqual((len(self.rows("scan")), self.items([no])[0]["count"]), (1, 1))
        self.assertNotIn("FAILED", Path(self.team, "loop.log").read_text())

    def test_a_monitor_changed_during_its_read_is_read_again(self):
        self.start()
        no = self.stalled_monitor()
        self.until(lambda: self.rows("scan"))
        with eng.data() as db:
            item = TimedRepo(db).get(no)
            db.execute("UPDATE timed SET spec=? WHERE id=?", (json.dumps(dict(item["spec"], matches=["other"])), no))
        os.write(self.scan_gate, b"x")
        self.until(lambda: len(self.rows("scan")) == 2)
        self.assertEqual(self.items([no])[0]["count"], 0)
        os.write(self.scan_gate, b"x")
        self.until(lambda: self.items([no])[0]["spec"]["pos"])
        self.assertEqual(self.items([no])[0]["count"], 0)

    def test_stop_is_bounded_while_round_log_read_is_blocked(self):
        self.start()
        started = time.monotonic()
        supervisor.request_stop(self.team)
        self.front.wait(timeout=3)
        self.assertLess(time.monotonic() - started, 1.9)
        self.assertEqual(self.rows("sent"), [])
        self.assertFalse(self.private.running())
        with eng.data() as db:
            self.assertEqual(value(db, "embedded")["state"], "stopped")

    def blocking_command(self):
        pid_file = Path(self.team, "check.pid")
        script = ("import os, sys, time; from pathlib import Path; "
                  "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(6)")
        return pid_file, [sys.executable, "-c", script, str(pid_file)]

    def command_identity(self, path):
        end = time.monotonic() + 4
        while not (path.exists() and (text := path.read_text())):
            self.assertLess(time.monotonic(), end, "observation command did not start")
            time.sleep(.025)
        pid, birth = int(text), born(int(text))
        self.assertIsNotNone(birth)
        self.addCleanup(self.until_reaped, pid, birth)
        return pid, birth

    def until_reaped(self, pid, birth):
        end = time.monotonic() + 7
        while born(pid) == birth:
            self.assertLess(time.monotonic(), end, "observation command survived cleanup")
            time.sleep(.025)

    def test_stop_reaps_a_running_project_check(self):
        pid_file, command = self.blocking_command()
        self.start(checks=[dict(name="sample", run=command, timeout=20)])
        os.write(self.gate, b"x")
        pid, birth = self.command_identity(pid_file)
        supervisor.request_stop(self.team)
        self.front.wait(timeout=3)
        self.assertNotEqual(born(pid), birth)
        self.assertEqual(self.rows("sent"), [])

    def test_adapter_shutdown_reaps_a_running_member_state_command(self):
        pid_file, command = self.blocking_command()
        with embedded.service(None, None, None, None, None, reporting=reporting) as channel:
            channel.submit_observation(lambda: loop.asked(command), None)
            pid, birth = self.command_identity(pid_file)
        self.assertNotEqual(born(pid), birth)

    def test_a_stuck_observation_still_trips_the_watchdog(self):
        self.start(stall=2)
        engine = self.private.running()["_engine"]
        self.until(lambda: len(self.rows("read")) == 2)
        self.assertNotEqual(self.private.running()["_engine"], engine)
        self.assertEqual(self.rows("sent"), [])
        self.assertIn("engine heartbeat stalled", Path(self.team, "loop.log").read_text())


if __name__ == "__main__":
    import unittest
    unittest.main()
