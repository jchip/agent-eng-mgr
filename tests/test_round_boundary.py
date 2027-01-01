import ast
from contextlib import contextmanager
import threading
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from engine import round_delivery, round_observation, team_round
from engine.supervisor import team_lock
import loop


class RoundBoundary(Case):
    def test_round_facade_leaves_delivery_implementations_in_place(self):
        source = Path(loop.__file__).read_text()
        functions = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        self.assertTrue({"prepare_send", "run_send", "act"}.issubset(functions))
        with patch("loop.time.time", return_value=42):
            with eng.data() as db:
                loop.value(db, "mode", "off")
            self.assertEqual(loop.one_round(), 42)
        for name in ("one_round", "run", "run_timed", "engine_child"):
            if name in functions:
                entry = functions[name]
                self.assertLessEqual(entry.end_lineno - entry.lineno + 1, 12, name)

    def test_one_round_samples_usage_after_round_and_returns_result(self):
        events = []
        fake_round = SimpleNamespace(run=lambda: events.append("run") or "done")
        with patch("loop._build_round", return_value=fake_round), \
             patch("loop.time.time", return_value=123), \
             patch("loop.sample_usage", side_effect=lambda now: events.append(("usage", now))):
            self.assertEqual(loop.one_round(), "done")
        self.assertEqual(events, ["run", ("usage", 123)])

    def test_a_scheduled_round_samples_usage_after_it_is_applied(self):
        events = []
        start = round_observation.RoundStart({}, "live", None, (), {}, ())
        fake = SimpleNamespace(start=lambda: start, observe=lambda given: (given, "seen"), apply=lambda *args: events.append(args))
        channel = SimpleNamespace(submit_observation=lambda observe, pulse: (observe(), pulse))
        with patch("loop._build_round", return_value=fake), patch("loop.sample_usage", side_effect=lambda now: events.append("usage")):
            (result, pulse), apply = loop._start_observation(channel, "pulse")
            self.assertEqual((result, pulse, events), ((start, "seen"), "pulse", []))
            apply(result)
            self.assertEqual(events, [(start, result), "usage"])
            fake.start = lambda: None       # the loop is off
            self.assertEqual(loop._start_observation(channel, None), (None, None))
            self.assertEqual(events[2:], ["usage"])

    def test_finite_run_reports_progress_after_a_failed_round(self):
        trace = []
        with patch("loop.one_round", side_effect=[RuntimeError("sample"), None]), \
             patch("loop.run_timed", side_effect=lambda now, runner: trace.append("timed")), \
             patch("loop.log"), patch("builtins.print"), patch("loop.time.sleep"):
            loop.run(2, 0, progress=lambda: trace.append("progress"))
        self.assertEqual(trace, ["progress", "timed", "progress"])

    def test_event_run_resolves_callbacks_and_reports_each_completed_poll(self):
        trace = []
        with patch("engine.loop_runtime.EventQueue") as queue, \
             patch("engine.loop_runtime.TimedEvents") as events, \
             patch("loop._start_observation", side_effect=lambda *args: trace.append("round") or (None, None)), \
             patch("loop.run_timed", side_effect=lambda now, runner: trace.append("timed")), \
             patch("loop.check_loop_lock", side_effect=lambda lock: trace.append("lock")), \
             patch("loop.time.time", return_value=100):
            queue.return_value.wait.side_effect = ["round", "probe", "timed", KeyboardInterrupt]
            events.return_value.probe.side_effect = lambda *args: trace.append("probe")
            with self.assertRaises(KeyboardInterrupt):
                loop.run(progress=lambda: trace.append("progress"))
        self.assertEqual(trace, ["lock", "round", "progress", "lock", "probe", "progress",
                                 "lock", "timed", "progress"])
        self.assertEqual(events.return_value.last_attempt, 100)
        self.assertEqual(events.return_value.retry_after, 0)
        events.return_value.close.assert_called_once_with()

    def test_lock_check_rejects_a_replacement_file(self):
        path = Path(self.team) / "loop.lock"
        with team_lock(self.team) as held:
            path.rename(path.with_suffix(".old"))
            path.touch()
            with self.assertRaisesRegex(eng.No, "a second loop could run"):
                loop.check_loop_lock(held)

    def test_the_round_is_made_of_small_roles(self):
        for module in (team_round, round_observation, round_delivery):
            tree = ast.parse(Path(module.__file__).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    names = [a.arg for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs) if a.arg != "self"]
                    self.assertLessEqual(len(names), 5, node.name)
                    self.assertIsNone(node.args.vararg or node.args.kwarg, node.name)
                if isinstance(node, ast.ClassDef):
                    hooks = [f for f in node.body if isinstance(f, ast.AnnAssign) and ast.unparse(f.annotation) == "Callable"]
                    self.assertLessEqual(len(hooks), 7, node.name)

    def test_a_plugin_that_changed_during_the_round_keeps_its_old_result(self):
        seen = SimpleNamespace(cfg={"machine_plugins": [dict(name="sample", enabled=True, every=5)]}, now=9)
        result = dict(ok=True, machines=["bench"])
        for every, stored in ((6, {}), (5, {"sample": ["bench"]})):
            team = {"machine_plugins": [dict(name="sample", enabled=True, every=every)]}
            with self.subTest(every=every), eng.data() as db:
                team_round.MachinePlugins(lambda: team, None).apply(db, seen, ({}, [("sample", result)]))
                self.assertEqual({k: v["machines"] for k, v in (loop.value(db, "machine_plugins") or {}).items()}, stored)


class Dispatch(unittest.TestCase):
    """Deliver invented actions. Nothing here reaches a pane, a command or a database."""

    def setUp(self):
        self.members = {"ada": {"pane": "%1"}, "ben": {"pane": "%2", "send": ["start"]}, "cleo": {"pane": "%3", "send": ["start"]}}
        self.now = {"members": {who: dict(m) for who, m in self.members.items()}, "meta": {}}
        self.mode, self.locked, self.trace, self.typed = "live", False, [], set()
        self.no_job = set()
        for target, value in (("value", lambda db, name: self.mode),
                              ("loop_notices", SimpleNamespace(typed_at=lambda db, key: 1 if key in self.typed else None))):
            hook = patch.object(round_delivery, target, value)
            hook.start()
            self.addCleanup(hook.stop)

    @contextmanager
    def data(self):
        self.assertFalse(self.locked)
        self.locked = True
        try:
            yield "db"
        finally:
            self.locked = False

    def signs(self, cfg):
        self.assertFalse(self.locked)
        self.trace.append("signs")

    def prepare(self, db, cfg, state, key):
        self.assertTrue(self.locked)
        self.trace.append("prepare " + key)
        return (None if key in self.no_job else {"key": key}), []

    def act(self, db, cfg, seat, state, key):
        self.assertTrue(self.locked)
        self.trace.append("act " + key)
        if key not in self.no_job:
            self.typed.add(key)
        return []

    def run_send(self, job, now, typed):
        typed.append(job["key"])

    def dispatch(self, *actions, restarted=()):
        self.trace.clear()
        self.typed.clear()
        gate = round_delivery.Gate(self.data, lambda: self.now, self.signs, lambda cfg, db, signs: cfg)
        dispatcher = round_delivery.Dispatcher(gate, lambda m, what: "send" in m and what != "rename", self.prepare,
                                               self.run_send, self.act, lambda *a: None)
        seen = SimpleNamespace(cfg={"members": self.members, "meta": {}}, states=dict.fromkeys(self.members, {}), seat=None, now=5)
        found = [dict(member=who, types=what, key=key, task=task) for who, what, key, task in actions]
        typed = dispatcher.dispatch(seen, SimpleNamespace(actions=found, restarted=set(restarted)))
        return sorted(n if isinstance(n, str) else n["key"] for n in typed)

    def test_each_route_gives_a_member_one_action_and_a_task_one_member(self):
        self.assertEqual(self.dispatch(("ada", "next", "next a", 1), ("ada", "save", "save a", None), ("ben", "next", "next b", 2),
                                       ("ben", "save", "save b", None), ("cleo", "next", "next c", 2), ("cleo", None, "told", None)),
                         ["next a", "next b"])
        self.assertEqual(self.trace, ["signs", "prepare next b", "signs", "act next a"])

    def test_only_an_undelivered_reminder_or_managed_stop_lets_the_next_action_try(self):
        for who in ("ada", "ben"):
            for managed, what, key, goes_on in ((False, "next", "remind x", True), (False, "stop", "stop x", False),
                                                (True, "stop", "stop x", True), (True, "next", "next x", False)):
                with self.subTest(who=who, managed=managed, key=key):
                    self.members[who]["manage_context"] = self.now["members"][who]["manage_context"] = managed
                    self.no_job = {key}
                    self.assertEqual(self.dispatch((who, what, key, None), (who, "save", "save x", None)), ["save x"] if goes_on else [])

    def test_a_managed_stop_and_rotation_come_before_other_actions(self):
        self.members["ada"]["manage_context"] = True
        actions = [("ada", "next", "next x", None), ("ada", "save", "idle-save x", None), ("ada", "stop", "stop x", None),
                   ("ada", "stop", "hold-stop x", None)]
        order = [n["key"] for n in round_delivery.by_member({"members": self.members}, [
            dict(member=who, types=what, key=key, task=task) for who, what, key, task in actions])["ada"]]
        self.assertEqual(order, ["hold-stop x", "stop x", "idle-save x", "next x"])

    def test_a_member_that_changed_since_the_round_began_gets_nothing(self):
        both = (("ada", "next", "next a", None), ("ben", "next", "next b", None))
        self.assertEqual(self.dispatch(*both), ["next a", "next b"])
        self.assertEqual(self.dispatch(*both, restarted=("ada", "ben")), [])
        self.mode = "dry"
        self.assertEqual(self.dispatch(*both), [])
        self.mode = "live"
        self.now["members"]["ada"]["pane"] = "%8"
        self.assertEqual(self.dispatch(*both), ["next b"])
        del self.now["members"]["ben"]
        self.assertEqual(self.dispatch(*both), [])

    def test_an_external_member_must_be_exactly_the_observed_one(self):
        action = ("ben", "next", "next b", None)
        self.members["ben"]["agent"] = "codex"
        self.assertEqual(self.dispatch(action), [])
        self.now["members"]["ben"]["agent"] = "codex"
        self.assertEqual(self.dispatch(action), ["next b"])
        self.now["meta"]["tmux"] = "other"
        self.assertEqual(self.dispatch(action), [])
        self.assertEqual(self.dispatch(("ben", "rename", "rename b", None)), [])        # it is never typed to

    def test_a_member_that_is_out_may_only_finish(self):
        for who in ("ada", "ben"):
            self.now["members"][who]["out"] = "away"
            for what in ("next", "stop", "save", "clear", "end-wait", "restart"):
                with self.subTest(who=who, what=what):
                    allowed = what in ("save", "clear", "end-wait") or (what == "restart" and who == "ben")
                    self.assertEqual(self.dispatch((who, what, what + " x", None)), [what + " x"] if allowed else [])
        reminder = lambda who: ((who, "next", "remind x", None), (who, "save", "save x", None))
        self.assertEqual((self.dispatch(*reminder("ada")), self.dispatch(*reminder("ben"))), ([], ["save x"]))

    def test_sends_run_beside_typing_and_are_joined_when_typing_fails(self):
        typing, done = threading.Event(), []

        def slow(job, now, typed):
            self.assertTrue(typing.wait(5))
            time.sleep(0.05)
            done.append(job["key"])

        def fail(*args):
            typing.set()
            raise RuntimeError("sample")

        self.run_send, self.act = slow, fail
        with self.assertRaisesRegex(RuntimeError, "sample"):
            self.dispatch(("ada", "next", "next a", None), ("ben", "next", "next b", None))
        self.assertEqual(done, ["next b"])
