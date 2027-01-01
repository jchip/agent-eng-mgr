"""Use temporary teams, fake clocks and fake sleep inhibitors."""
from contextlib import contextmanager
import fcntl
import io
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import Mock, patch

from test_eng import Case, ROOT, eng
import dash
import loop
from engine import host_power
from store import loop_notices
from store.timed import TimedRepo
from store.timed_watch import TimedWatch


class Clock:
    def __init__(self):
        self.wall, self.mono = 1_750_000_000, 0

    def advance(self, seconds, *, wall_only=False):
        self.wall += seconds
        if not wall_only:
            self.mono += seconds

    @contextmanager
    def fake(self):
        with patch("time.time", lambda: self.wall), patch("time.monotonic", lambda: self.mono), \
                patch("time.sleep", self.advance):
            yield


class FakeChild:
    def __init__(self, stdin=None):
        self.stdin = io.BytesIO() if stdin == subprocess.PIPE else None
        self.status = None
        self.signals = []

    def poll(self):
        return self.status

    def wait(self, timeout=None):
        if self.stdin and self.stdin.closed and self.status is None:
            self.status = 0
        if self.status is None:
            raise subprocess.TimeoutExpired("fake helper", timeout)
        return self.status

    def terminate(self):
        self.signals.append("terminate")
        self.status = -15


class HostPower(Case):
    def setUp(self):
        super().setUp()
        self.clock = Clock()
        self.mode("live")

    def mode(self, state):
        with eng.data() as db:
            loop.value(db, "mode", state)

    def test_plan_holds_awake_only_for_live_work_or_a_pending_wake(self):
        watch = TimedWatch(self.team, loop.CHECK_TTL)
        self.addCleanup(watch.close)

        def held(expected):
            watch.refresh()
            self.assertEqual(watch.plan.keep_awake, expected)

        held(False)
        task = self.add(only=["ada"])
        held(False)
        self.gets("ada", task)
        held(True)
        self.mode("dry")
        held(False)
        self.mode("live")
        self.done("ada", task)
        held(False)
        scheduled = self.add()
        with eng.data() as db:
            eng.put(db, scheduled, not_before=self.clock.wall + 180)
        held(True)
        with eng.data() as db:
            eng.put(db, scheduled, not_before=None)
            loop.value(db, "untils", {str(scheduled): {"task": scheduled, "by": self.clock.wall + 300}})
        held(True)
        with eng.data() as db:
            loop.value(db, "untils", {str(scheduled): {"task": scheduled, "ended": "matched"}})
        held(False)
        with eng.data() as db:
            timed = TimedRepo(db).add("schedule", "example", "ada", self.clock.wall + 300, {})
        held(True)
        with eng.data() as db:
            TimedRepo(db).change(timed, "paused")
        held(False)
        with eng.data() as db:
            loop.value(db, "timed_wakes", {"ada": "timed result"})
        held(True)
        self.mode("off")
        held(False)

    def monitors(self):
        """A log monitor and a command monitor, both due in 10 seconds."""
        due, log = self.clock.wall + 10, Path(self.dir, "sample.log")
        log.write_text("")
        spec = dict(trigger=dict(kind="every", value="10s", until=None, max_runs=None), wake="always")
        with eng.data() as db:
            repo = TimedRepo(db)
            return (repo.add("monitor", "log", "ada", due, dict(spec, log=str(log), pos=0, anchor=None, matches=["ready"])),
                    repo.add("monitor", "command", "ada", due, dict(spec, argv=["unused"])))

    def poll(self, item):
        """The command of this monitor runs until the returned lock is closed."""
        path = Path(self.dir, f"{item}.log")
        lock = path.with_suffix(".lock").open("wb")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with eng.data() as db:
            repo = TimedRepo(db)
            repo.start(repo.get(item), self.clock.wall, f"token-{item}", str(path))
        return path

    def test_monitors_stay_scheduled_but_never_hold_the_host_awake(self):
        watch = TimedWatch(self.team, loop.CHECK_TTL)
        self.addCleanup(watch.close)
        log, command = self.monitors()

        def plan(awake):
            watch.refresh()
            self.assertEqual(watch.plan.keep_awake, awake)
            return watch.plan

        due = self.clock.wall + 10
        self.assertEqual(plan(False).active, (due, due))
        with eng.data() as db:
            TimedRepo(db).change(command, "waiting")
        self.assertEqual((plan(False).active, watch.plan.waiting), ((due,), (due,)))
        path = self.poll(command)
        for status in ("running", "cancelling"):
            with self.subTest(status=status), eng.data() as db:
                TimedRepo(db).change(command, status)
            self.assertEqual(plan(False).jobs, ((status, str(path)),))

        for kind, at in (("job", due + 60), ("schedule", due - 5)):     # after and before the monitors
            for status in ("active", "waiting", "running", "cancelling"):
                with self.subTest(kind=kind, status=status):
                    with eng.data() as db:
                        item = TimedRepo(db).add(kind, "example", "ada", at, {})
                        TimedRepo(db).change(item, status)
                    plan(True)
                    self.mode("dry")
                    plan(False)
                    self.mode("live")
                    with eng.data() as db:
                        TimedRepo(db).change(item, "done")
                    plan(False)
        with eng.data() as db:
            loop.value(db, "timed_wakes", {"ada": "timed wake sample"})
        plan(True)
        with eng.data() as db:
            loop.value(db, "timed_wakes", {})
        task = self.add(only=["ada"])
        plan(False)
        self.gets("ada", task)
        plan(True)

    def test_the_engine_polls_monitors_without_an_inhibitor_until_work_starts(self):
        log, command = self.monitors()
        self.poll(command)
        task = self.add(only=["ada"])
        children, seen = [], []

        def spawn(argv, *, stdin, **kwargs):
            self.assertEqual(argv, ["fake-inhibitor"])
            children.append(FakeChild(stdin))
            return children[-1]

        def round_step():
            with eng.data() as db:
                repo = TimedRepo(db)
                seen.append((repo.get(log)["due"] - start, repo.get(command)["status"],
                             [child.poll() for child in children]))
            if len(seen) == 3:
                self.gets("ada", task)
            elif len(seen) == 4:
                self.done("ada", task)
            elif len(seen) == 5:
                raise KeyboardInterrupt

        start = self.clock.wall
        with self.clock.fake(), patch("loop._start_observation", side_effect=lambda *args: round_step() or (None, None)), \
                patch.object(host_power, "inhibitor_command", return_value=(["fake-inhibitor"], subprocess.PIPE)), \
                patch.object(host_power.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(KeyboardInterrupt):
                loop.run()
        # A round comes before a poll that is due at the same time.
        self.assertEqual(seen, [(10, "running", []), (20, "running", []), (30, "running", []),
                                (50, "running", [None]), (60, "running", [0])])

    def gaps(self):
        with eng.data() as db:
            return [dict(n) for n in loop_notices.unread(db, live=True) if n["key"].startswith("engine gap ")]

    def run_gap(self, wall_only, *, expect=True):
        entered = []

        def round_step():
            entered.append(self.clock.wall)
            if len(entered) == 1:
                self.clock.advance(240, wall_only=wall_only)
            if len(entered) == 3:
                raise KeyboardInterrupt

        with self.clock.fake(), patch("loop._start_observation", side_effect=lambda *args: round_step() or (None, None)):
            with self.assertRaises(KeyboardInterrupt):
                loop.run()
            gaps = self.gaps()
            if not expect:
                self.assertEqual(gaps, [])
                return
            self.assertEqual(len(gaps), 1)
            self.assertEqual(gaps[0]["mark"], "LATER")
            text = gaps[0]["text"]
            for at in entered[:2]:
                self.assertIn(time.strftime("%H:%M:%S", time.localtime(at)), text)
            self.assertEqual("possible host sleep" in text, wall_only)
            snapshot = dash.snapshot()
            self.assertIn(text, str(dash.lead_part(snapshot, self.clock.wall)))
            with eng.data() as db:
                loop_notices.mark_told(db, gaps[0]["id"], self.clock.wall)
            self.assertNotIn(text, str(dash.lead_part(dash.snapshot(), self.clock.wall)))

    def test_wall_gap_with_little_monotonic_time_alerts_once(self):
        self.run_gap(wall_only=True)

    def test_long_round_does_not_claim_possible_sleep(self):
        self.run_gap(wall_only=False)

    def test_a_gap_while_off_does_not_alert(self):
        self.mode("off")
        self.run_gap(wall_only=True, expect=False)

    def test_the_engine_acquires_on_start_and_releases_on_idle_and_exit(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        children = []
        hit = []
        observed = []

        def spawn(argv, *, stdin, **kwargs):
            self.assertEqual(argv, ["fake-inhibitor"])
            child = FakeChild(stdin)
            children.append(child)
            return child

        def round_step():
            hit.append(self.clock.mono)
            observed.append([(child.poll(), child.stdin.closed) for child in children])
            if len(hit) == 1:
                self.done("ada", task)
            elif len(hit) == 2:
                with eng.data() as db:
                    TimedRepo(db).add("schedule", "example", "ada", self.clock.wall + 300, {})
            else:
                raise KeyboardInterrupt

        with self.clock.fake(), patch("loop._start_observation", side_effect=lambda *args: round_step() or (None, None)), \
                patch.object(host_power, "inhibitor_command", return_value=(["fake-inhibitor"], subprocess.PIPE)), \
                patch.object(host_power.subprocess, "Popen", side_effect=spawn):
            with self.assertRaises(KeyboardInterrupt):
                loop.run()
        self.assertEqual(hit, [0, 15, 30])
        self.assertEqual(observed, [[(None, False)], [(0, True)], [(0, True), (None, False)]])
        self.assertEqual([(child.poll(), child.stdin.closed, child.signals) for child in children],
                         [(0, True, []), (0, True, [])])

    def test_macos_uses_the_engine_pid_and_reaps_its_own_child(self):
        child = FakeChild()
        with patch.object(host_power.sys, "platform", "darwin"), \
                patch.object(host_power.shutil, "which", return_value="/example/caffeinate") as which, \
                patch.object(host_power.subprocess, "Popen", return_value=child) as launch:
            inhibitor = host_power.Inhibitor(Mock())
            inhibitor.sync(True, 0)
            inhibitor.sync(True, 10)
            inhibitor.sync(False, 20)
            inhibitor.close()
        which.assert_called_once_with("caffeinate")
        launch.assert_called_once_with(["/example/caffeinate", "-i", "-w", str(os.getpid())],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(child.signals, ["terminate"])
        self.assertEqual(child.poll(), -15)

    def test_linux_releases_when_the_engine_disappears(self):
        work = Path(self.dir)
        helper = work / "systemd-inhibit"
        helper.write_text(f"#!{sys.executable}\n"
                          "import json, subprocess, sys\nfrom pathlib import Path\n"
                          "Path('helper-ready').write_text(json.dumps(sys.argv[1:6]))\n"
                          "code = subprocess.call(sys.argv[6:])\n"
                          "Path('helper-released').write_text(str(code))\n")
        helper.chmod(0o700)
        driver = """
import os, sys, time
from pathlib import Path
from unittest.mock import patch
from engine import host_power
with patch.object(host_power.sys, 'platform', 'linux'), patch.object(host_power.shutil, 'which', return_value=sys.argv[1]):
    helper = host_power.Inhibitor(print)
    helper.sync(True, 0)
end = time.monotonic() + 5
while not Path('helper-ready').exists() and time.monotonic() < end:
    time.sleep(0.02)
time.sleep(0.2)
os._exit(0 if Path('helper-ready').exists() and helper.child.poll() is None else 1)
"""
        result = subprocess.run([sys.executable, "-c", driver, str(helper)], cwd=work,
                                env={**os.environ, "PYTHONPATH": str(Path(ROOT, "eng"))}, timeout=10)
        self.assertEqual(result.returncode, 0, "helper exited before its engine")
        args = (work / "helper-ready").read_text()
        self.assertIn("--what=idle", args)
        self.assertIn("--mode=block", args)
        self.assertIn("--no-ask-password", args)
        released = work / "helper-released"
        deadline = time.monotonic() + 5
        while not released.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(released.read_text(), "0")

    def test_unavailable_utility_does_not_retry_on_every_probe(self):
        log = Mock()
        inhibitor = host_power.Inhibitor(log)
        with patch.object(host_power.sys, "platform", "linux"), \
                patch.object(host_power.shutil, "which", return_value=None) as which, \
                patch.object(host_power.subprocess, "Popen") as launch:
            for now in (0, 15, 30, 59, 60):
                inhibitor.sync(True, now)
            self.assertEqual(which.call_count, 2)
            log.assert_called_once_with("Idle sleep inhibitor unavailable")
            launch.assert_not_called()
            inhibitor.sync(False, 61)
            inhibitor.sync(True, 62)
        self.assertEqual(log.call_count, 2)

    def test_a_restarted_inhibitor_reaps_the_failed_child(self):
        first, second = FakeChild(subprocess.PIPE), FakeChild(subprocess.PIPE)
        log = Mock()
        inhibitor = host_power.Inhibitor(log)
        with patch.object(host_power, "inhibitor_command", return_value=(["fake-inhibitor"], subprocess.PIPE)), \
                patch.object(host_power.subprocess, "Popen", side_effect=[first, second]) as launch:
            inhibitor.sync(True, 0)
            first.status = 1
            inhibitor.sync(True, 15)
            self.assertTrue(first.stdin.closed)
            self.assertEqual(launch.call_count, 1)
            inhibitor.sync(True, 60)
            self.assertEqual(launch.call_count, 2)
            inhibitor.close()
        self.assertTrue(second.stdin.closed)
        log.assert_called_once_with("Idle sleep inhibitor exited")

    def test_failed_spawn_can_retry_without_leaving_owned_state(self):
        log = Mock()
        inhibitor = host_power.Inhibitor(log)
        child = FakeChild()
        with patch.object(host_power, "inhibitor_command", return_value=(["fake-inhibitor"], subprocess.DEVNULL)), \
                patch.object(host_power.subprocess, "Popen", side_effect=[OSError("unavailable"), child]) as launch:
            inhibitor.sync(True, 0)
            self.assertIsNone(inhibitor.child)
            inhibitor.sync(True, 15)
            self.assertEqual(launch.call_count, 1)
            inhibitor.sync(True, 60)
            inhibitor.close()
        self.assertEqual(child.signals, ["terminate"])
        log.assert_called_once_with("Could not start the idle sleep inhibitor")
