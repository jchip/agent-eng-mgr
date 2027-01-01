"""Supervised rounds report each finished step, even when sends overlap typing."""
from contextlib import contextmanager
import os
import select
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from engine import loop_runtime, round_delivery, team_round
from engine.progress import completed, reporting
from engine.supervisor import team_lock
import loop


class Steps(unittest.TestCase):
    """Invented members, sends and typing. Nothing reaches a pane or a database."""

    def setUp(self):
        self.trace, self.locked, self.typed = [], False, set()
        for target, fake in (("value", lambda db, name: "live"),
                             ("loop_notices", SimpleNamespace(typed_at=lambda db, key: key in self.typed))):
            hook = patch.object(round_delivery, target, fake)
            hook.start()
            self.addCleanup(hook.stop)

    def progress(self):
        self.assertFalse(self.locked, "reported inside a transaction")
        self.assertIs(threading.current_thread(), threading.main_thread())
        self.trace.append("progress")

    @contextmanager
    def data(self):
        self.locked = True
        try:
            yield "db"
        finally:
            self.locked = False

    def act(self, db, cfg, seat, state, key):
        self.trace.append(key)
        self.typed.add(key)
        return []

    def dispatch(self, typing=(), sending=(), run_send=None, act=None):
        members = {**{who: {} for who in typing}, **{who: {"send": True} for who in sending}}
        cfg = {"members": members, "meta": {}}
        gate = round_delivery.Gate(self.data, lambda: cfg, lambda cfg: None, lambda cfg, db, signs: cfg)
        dispatcher = round_delivery.Dispatcher(gate, lambda m, what: "send" in m, lambda db, cfg, s, key: ({"key": key}, []),
                                               run_send, act or self.act, lambda *a: None)
        seen = SimpleNamespace(cfg=cfg, states=dict.fromkeys(members, {}), seat=None, now=5)
        actions = [dict(member=who, types="next", key=who, task=None) for who in members]
        dispatcher.dispatch(seen, SimpleNamespace(actions=actions, restarted=set()))

    def test_each_direct_action_reports_after_its_transaction(self):
        with reporting(self.progress):
            self.dispatch(typing=("ada", "ben"))
        self.assertEqual(self.trace, ["ada", "progress", "ben", "progress"])

    def test_each_send_pulses_during_typing_with_recovery_pending(self):
        gates = {who: threading.Event() for who in ("ada", "ben")}
        reader, writer = os.pipe()

        def send(job, now, typed):
            key = job["key"]
            self.trace.append(key if gates[key].wait(5) else "timeout")

        def act(*args):
            for who in ("ben", "ada"):             # finish in reverse order while the lock is held
                self.assertFalse(select.select([reader], [], [], 0)[0])
                gates[who].set()
                self.assertTrue(select.select([reader], [], [], 2)[0])
                self.assertEqual(os.read(reader, 10), b".")
                self.assertEqual(self.trace[-1], who)
            return []

        def run(*, lock, progress):
            self.dispatch(typing=("cleo",), sending=gates, run_send=send, act=act)
            progress()

        def keep(db, notices, now):
            self.trace.append(threading.current_thread())

        with tempfile.TemporaryFile() as lock, os.fdopen(reader, "rb") as reply, patch.object(loop_runtime.signal, "signal"):
            loop_runtime.engine_child(self.data, keep, run, os.dup(lock.fileno()), writer, ("sample", "stalled"))
            completed()                          # the reporting context ended with the engine
            self.assertEqual(reply.read(), b"R.")
        self.assertEqual(self.trace, ["ben", "ada", threading.current_thread()])

    def test_a_failed_send_is_finished_too(self):
        def run_send(job, now, typed):
            raise RuntimeError("sample")

        with patch("threading.excepthook"), reporting(self.progress, lambda: self.trace.append("pulse")):
            self.dispatch(sending=("ada",), run_send=run_send)
        self.assertEqual(self.trace, ["pulse"])

    def test_nothing_is_reported_while_a_send_or_an_action_hangs(self):
        reported = threading.Event()

        def hang(*args):
            self.trace.append(reported.wait(0.3))
            return []

        with reporting(reported.set, reported.set):
            self.dispatch(typing=("ada",), act=hang)
            self.assertTrue(reported.is_set())
            reported.clear()
            self.dispatch(sending=("ben",), run_send=hang)
            self.assertTrue(reported.is_set())
        self.assertEqual(self.trace, [False, False])

    def test_a_round_reports_its_slow_phases_and_before_the_lead_wake(self):
        def step(name, result=None):
            return lambda *args: self.trace.append(name) or result

        seen = SimpleNamespace(cfg={}, seat=None, now=5, states={})
        part = lambda **steps: SimpleNamespace(**steps)
        with patch.object(team_round, "value", return_value="live"), patch.object(team_round.Round, "current", return_value=True), \
             reporting(self.progress):
            round_ = team_round.Round(
                data=self.data, team=dict, write=None, observer=part(observe=step("observe", seen)),
                plugins=part(collect=step("plugins"), apply=step("store")), checks=part(collect=step("checks"), apply=step("store")),
                recorder=part(record=lambda db, seen: (seen, None)),
                planner=part(plan=step("plan", part(decision=None, checkin=None))),
                dispatcher=part(dispatch=step("dispatch", [])), wake_lead=step("wake"), log=step("log"))
            start = team_round.RoundStart({}, "live", None, (), {}, ([], {}, None))
            round_.apply(start, round_.observe(start))
        self.assertEqual(self.trace, ["observe", "progress", "plugins", "progress", "checks", "progress", "store", "store",
                                      "plan", "dispatch", "progress", "wake", "log"])

    def test_each_observed_member_reports(self):
        observer = team_round.Observer(*[None] * 4, lambda m, seat: self.trace.append(m["name"]) or {"state": "idle"}, None, None)
        cfg = {"lost": {}, "members": {who: {"name": who} for who in ("ada", "ben")}}
        with reporting(self.progress):
            observer._states(cfg, None, False)
        self.assertEqual(self.trace, ["ada", "progress", "ben", "progress"])


class Forwarding(Case):
    def test_unsupervised_progress_still_reports_only_the_round(self):
        trace = []
        with patch("loop.one_round", side_effect=completed), patch("loop.run_timed"):
            loop.run(1, 0, progress=lambda: trace.append("progress"))
            completed()
            loop.run(1, 0)
        self.assertEqual(trace, ["progress"])

    def test_a_recovery_notice_commits_once_at_the_first_step(self):
        counts = []

        def notices():
            with eng.data() as db:
                return len(eng.col(db, "SELECT id FROM notice WHERE key LIKE 'engine restart %'"))

        def one_round():
            for _ in range(2):
                completed()
                counts.append(notices())

        reader, writer = os.pipe()
        run = loop.run
        with team_lock(self.team) as lock, os.fdopen(reader, "rb") as reply:
            with patch("loop.one_round", one_round), patch("loop.run_timed"), patch.object(loop_runtime.signal, "signal"), \
                 patch("loop.run", lambda **kw: run(1, 0, **kw)):
                loop.engine_child(os.dup(lock.fileno()), writer, ("sample", "engine heartbeat stalled"))
            self.assertEqual(reply.read(), b"R..")
        self.assertEqual(counts, [1, 1])


if __name__ == "__main__":
    unittest.main()
