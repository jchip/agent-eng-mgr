"""A slow round is not a stuck engine. Real supervisor, pipe, engine, round and store. Only the members are made up."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
from private_processes import born
from private_supervisor import PrivateSupervisor
from engine import supervisor
import loop

STALL, SLOW, MEMBERS = 3, 0.8, 6        # one delivery is far below the threshold, all together are above it
SERVER = ["1", "1"]

PROGRAM = '''
import json, os, sys, time
sys.path.insert(0, {eng!r})
import eng, lead_wake, loop, window
from engine import supervisor

def note(*words):
    with open({seen!r}, "a") as f:
        print(*words, file=f)

def deliver(cfg, pane, line, before_enter=None, *, seen, agent=None):
    begun = time.monotonic()
    time.sleep({hang} if pane == {hangs!r} else {slow})
    before_enter()
    note("sent", begun, time.monotonic())

_, what, where, lock, *rest = sys.argv
if what == "_supervisor":
    supervisor.supervise(where, os.path.abspath(__file__), int(lock), rest[0], supervisor.Timing(**json.loads(rest[1])))
else:
    window.server = lambda cfg: {server!r}
    window.seats = lambda cfg: lambda pid: (None, 0)
    window.tmux = lambda cfg, *words: None
    loop.look = lambda m, seat: dict(state="idle", since={since!r}, used=0, session=m["pane"])
    lead_wake.deliver_line = deliver
    note("engine", os.getpid(), os.getppid())
    os.environ["ENG_DIR"] = where
    loop.engine_child(int(lock), int(rest[0]), json.loads(rest[1]))
'''


# A runner that starts this fixture, names its front, supervisor and engine, and then waits to be killed.
RUNNER = """
import json, sys
from test_supervisor_progress import SlowRound, born
case = SlowRound()
case.setUp()
case.start()
print(json.dumps([case.team, case.processes()]), flush=True)
sys.stdin.readline()
"""


class SlowRound(Case):
    def setUp(self):
        super().setUp()
        self.supervision = PrivateSupervisor(self.team)         # ends the supervisor if this runner is killed
        self.addCleanup(self.supervision.close)

    def start(self, hangs=None):
        """A live team where every member is idle and has a task of its own, so one round types to all of them."""
        self.seen = Path(self.dir, "seen")
        config = eng.team()
        sample = config["members"]["ada"]
        config["members"] = {f"w{n}": {**sample, "name": f"w{n}", "pane": f"%{n}"} for n in range(1, MEMBERS + 1)}
        eng.config("lead", json.dumps(config))
        for who in config["members"]:
            self.add(only=[who])
        with eng.data() as db:
            loop.value(db, "tmux", SERVER)
            loop.value(db, "mode", "live")
        program = Path(self.dir, "program.py")
        program.write_text(PROGRAM.format(eng=str(Path(ROOT, "eng")), seen=str(self.seen), server=SERVER, slow=SLOW,
                                          hangs=hangs, hang=STALL * 10, since=time.time() - 600))
        code = ("import sys; from contextlib import nullcontext; from engine import supervisor; "
                "supervisor.run(sys.argv[1], sys.argv[2], nullcontext, "
                f"supervisor.Timing(stall={STALL}, poll=.05, grace=.15, retry=.1, max_retry=.2))")
        self.front = front = subprocess.Popen([sys.executable, "-c", code, self.team, str(program)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 env={**self.supervision.env(), "HOME": self.dir})
        self.addCleanup(front.wait, timeout=8)
        self.addCleanup(supervisor.request_stop, self.team)

    def rows(self, what):
        """What the engines wrote down. A file, because a delivery holds the store's lock."""
        rows = map(str.split, self.seen.read_text().splitlines()) if self.seen.exists() else ()
        return [list(map(float, row[1:])) for row in rows if row[0] == what]

    def processes(self):
        """[[pid, birth]] of the front, the supervisor and the engine."""
        self.until(lambda: self.rows("engine"), 10)
        engine, supervisor_pid = map(int, self.rows("engine")[0])
        return [[pid, born(pid)] for pid in (self.front.pid, supervisor_pid, engine)]

    def until(self, read, seconds):
        deadline = time.monotonic() + seconds
        while not read():
            self.assertLess(time.monotonic(), deadline, "it did not happen in time")
            time.sleep(0.05)

    def notices(self):
        with eng.data() as db:
            return eng.col(db, "SELECT text FROM notice WHERE key LIKE 'engine restart %'")

    def test_a_killed_runner_leaves_no_supervisor_and_spares_the_other_fixture(self):
        self.start()
        foreign = self.processes()
        runner = subprocess.Popen([sys.executable, "-c", RUNNER], cwd=Path(__file__).parent,
                                  env=dict(os.environ, TMPDIR=self.dir),     # its folders go with this test's folder
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        for close in (runner.stdin.close, runner.stdout.close, runner.wait, runner.kill):
            self.addCleanup(close)
        self.assertTrue(select.select([runner.stdout], [], [], 15)[0], "the runner did not start")
        team, owned = json.loads(runner.stdout.readline())
        gone = lambda: all(born(pid) != birth for pid, birth in owned)
        self.addCleanup(self.until, gone, 10)
        self.addCleanup(supervisor.request_stop, team)          # if the fixture failed to end them
        self.assertTrue(all(born(pid) == birth for pid, birth in owned))
        runner.kill()
        runner.wait(timeout=5)
        self.until(gone, 8)
        self.assertTrue(all(born(pid) == birth for pid, birth in foreign))

    def test_a_round_of_slow_deliveries_keeps_the_engine(self):
        self.start()
        self.until(lambda: len(self.rows("sent")) == MEMBERS or len(self.rows("engine")) > 1, 20)
        self.assertEqual(len(self.rows("engine")), 1, f"restarted after {len(self.rows('sent'))} of {MEMBERS} deliveries")
        sent = self.rows("sent")
        self.assertGreater(sent[-1][1] - sent[0][0], STALL)                     # else the test shows nothing
        self.assertLess(max(end - begun for begun, end in sent), STALL / 2)
        time.sleep(0.5)                                                         # some polls of the supervisor later
        self.assertEqual((len(self.rows("engine")), self.notices()), (1, []))

    def test_a_delivery_that_hangs_is_still_a_stall(self):
        self.start(hangs="%2")
        self.until(lambda: len(self.rows("engine")) > 1, 15)
        self.assertEqual(len(self.rows("sent")), 1)                             # there was progress before it
