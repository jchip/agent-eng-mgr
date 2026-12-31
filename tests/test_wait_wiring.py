"""The member round keeps a waiting member's context. The wait policy is made up here."""
import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
try:
    wait_compact = importlib.import_module("engine.wait_compact")
except ImportError:         # the policy is another change; only its three calls matter here
    wait_compact = types.ModuleType("engine.wait_compact")
    wait_compact.review = lambda member: False
    wait_compact.protected = wait_compact.permits = lambda *args: False
    sys.modules["engine.wait_compact"] = wait_compact

from test_eng import Case, eng
from domain.values import ActionKind as Action
from engine import idle_rotation, member_context
from store.state import value

SINCE, TTL = 1000.0, 3600


class Wiring(Case):
    def setUp(self):
        super().setUp()
        self.cfg = eng.team()
        self.cfg["members"]["ada"].update(agent="claude", manage_context=True, pane="%1")
        self.cfg.setdefault("limits", {})["cache_minutes"] = {self.cfg["members"]["ada"]["group"]: TTL // 60}
        self.waits, self.allow = True, True
        for name, fake in (("protected", lambda *a: self.waits), ("permits", lambda *a: self.allow),
                           ("review", lambda member: False)):
            guard = patch.object(wait_compact, name, fake)
            guard.start()
            self.addCleanup(guard.stop)
        fresh = patch.object(idle_rotation, "fresh", return_value=False)
        fresh.start()
        self.addCleanup(fresh.stop)

    def state(self, **more):
        return dict(state="idle", since=SINCE, used=100_000, session="one", agent="claude", **more)

    def permits(self, what, key, now):
        with eng.data() as db:
            return bool(idle_rotation.permits(db, self.cfg, "ada", self.state(), now, what, key))

    def review(self, now):
        sent = []
        member = types.SimpleNamespace(cfg=self.cfg, who="ada", s=self.state(), now=now, tell=lambda *a: None,
                                       types=lambda what, key, *a, **kw: sent.append((what, key)),
                                       pending_stop=lambda db, who: (None, None), ready_task=lambda: None,
                                       context=types.SimpleNamespace(can_type=lambda m: True))
        flow = types.SimpleNamespace(clear=None, team=None, rotation_source=lambda *a: None)
        with eng.data() as db:
            member.db = db
            used = idle_rotation.review(member, flow)
            return used, sent, idle_rotation.entry(db, "ada")

    def keep(self, item):
        with eng.data() as db:
            idle_rotation.remember(db, "ada", item)

    def test_a_wait_plans_and_permits_no_reset(self):
        late = SINCE + TTL - 60
        used, sent, item = self.review(late)
        self.assertEqual((used, sent, item["waited"]), (False, [], SINCE))
        for what, key in ((Action.SAVE, idle_rotation.SAVE + "ada 1000 one"),
                          (Action.CLEAR, idle_rotation.CLEAR + "ada 1000 one"), (Action.COMPACT, "compact ada 1")):
            self.assertFalse(self.permits(what, key, late), what)
        self.assertTrue(self.permits(Action.NEXT, "answer ada", late))
        with eng.data() as db:
            self.assertFalse(idle_rotation.pause_for_checkpoint(db, self.cfg, "ada", self.state(), late))

    def test_native_members_get_no_reset_during_a_wait_either(self):
        self.cfg["members"]["ada"].pop("manage_context")
        for what in idle_rotation.RESET_ACTIONS:
            self.assertFalse(self.permits(what, "clear ada", SINCE + 10), what)
            self.waits = False
            self.assertTrue(self.permits(what, "clear ada", SINCE + 10), what)
            self.waits = True

    def test_a_save_already_sent_is_dropped_by_the_wait(self):
        self.keep({"phase": "saving", "at": SINCE, "session": "one", "epoch": 5, "key": "idle-save ada 1000 one"})
        used, sent, item = self.review(SINCE + 30)
        self.assertEqual((used, sent, item), (False, [], {"session": "one", "epoch": 5, "waited": SINCE}))

    def test_a_clear_in_flight_is_still_verified_and_a_blocked_one_stays_blocked(self):
        self.keep({"phase": "clearing", "at": SINCE, "session": "one", "pane": "%1", "key": "idle-clear ada 1000 one"})
        self.assertEqual(self.review(SINCE + 1)[::2][0], True)
        self.assertFalse(self.permits(Action.NEXT, "wait-compact ada", SINCE + 1))
        self.keep({"phase": "blocked", "at": SINCE, "session": "one", "why": "sample"})
        used, sent, item = self.review(SINCE + 30)
        self.assertEqual((used, item["phase"]), (True, "blocked"))
        self.assertFalse(self.permits(Action.NEXT, "wait-compact ada", SINCE + 30))

    def test_the_work_that_ends_a_wait_is_not_held_back(self):
        task = self.add(only=["ada"])
        eng.next_task("ada")
        self.assertTrue(task)
        self.review(SINCE + 600)
        self.waits = False
        for now in (SINCE + 900, SINCE + TTL + 600):
            with self.subTest(now=now):
                self.assertTrue(self.permits(Action.NEXT, "answer ada", now))
                used, sent, item = self.review(now)
                self.assertEqual((used, sent, item.get("phase")), (False, [], None))

    def test_a_cancelled_wait_keeps_free_cleanup_while_the_cache_is_warm(self):
        self.review(SINCE + 600)
        self.waits = False
        used, sent, item = self.review(SINCE + TTL - 60)
        self.assertEqual((used, [what for what, _ in sent]), (True, [Action.SAVE]))
        used, sent, item = self.review(SINCE + TTL + 600)
        self.assertEqual((used, sent, item.get("phase")), (False, [], None))

    def test_without_a_wait_the_old_policy_stays(self):
        self.waits = False
        used, sent, _ = self.review(SINCE + TTL - 60)
        self.assertEqual((used, [what for what, _ in sent]), (True, [Action.SAVE]))
        used, sent, item = self.review(SINCE + TTL + 600)
        self.assertEqual(item["phase"], "blocked")

    def test_a_requested_checkpoint_goes_through(self):
        with eng.data() as db:
            value(db, member_context.CHECKPOINTS, {"ada": {"episode": "ada 1000 one", "at": SINCE + 1}})
        used, sent, _ = self.review(SINCE + 30)
        self.assertEqual((used, [what for what, _ in sent]), (True, [Action.SAVE]))
        with eng.data() as db:
            self.assertFalse(member_context.wait_holds(db, self.cfg, "ada", self.state(), SINCE + 30))
            value(db, "saved", {"ada": {"at": SINCE + 40, "file": "/sample"}})
            later = dict(self.state(), since=SINCE + 50)
            self.assertFalse(member_context.wait_holds(db, self.cfg, "ada", later, SINCE + 60))
            value(db, "saved", {"ada": {"at": SINCE, "file": "/sample"}})
            self.assertTrue(member_context.wait_holds(db, self.cfg, "ada", later, SINCE + 60))

    def test_wait_compact_keys_are_the_policys_to_decide(self):
        for managed in (True, False):
            self.cfg["members"]["ada"]["manage_context"] = managed
            self.assertTrue(self.permits(Action.COMPACT, "wait-compact ada 1", SINCE + 10))
            self.allow = False
            self.assertFalse(self.permits(Action.COMPACT, "wait-compact ada 1", SINCE + 10))
            self.allow = True
        self.cfg["members"]["ada"]["out"] = True
        self.assertFalse(self.permits(Action.COMPACT, "wait-compact ada 1", SINCE + 10))


class Round(Case):
    """The policy's review comes after health and before rotation."""
    def decide(self, state, consumed, stop=None):
        from engine import member_decisions
        calls = []
        cfg = {"members": {"ada": {"manage_context": True}}}
        with eng.data() as db, patch.object(wait_compact, "review", lambda m: calls.append("review") or consumed), \
                patch.object(member_decisions.Member, "health", lambda m: calls.append("health")):
            fields = {name: None for name in member_decisions.Member.__dataclass_fields__}
            fields.update(db=db, cfg=cfg, who="ada", s={"state": state, "since": 0.0}, now=1.0,
                          never_type=lambda *a, **kw: None, pending_stop=lambda db, who: (stop, "stop ada"),
                          context=types.SimpleNamespace(rotate=lambda m: calls.append("rotate") or True))
            member_decisions.Member(**fields).decide()
        return calls

    def test_review_runs_for_every_state_and_can_take_the_round(self):
        self.assertEqual(self.decide("busy", False), ["health", "review", "rotate"])
        self.assertEqual(self.decide("waiting", False), ["review", "rotate"])
        self.assertEqual(self.decide("idle", True), ["health", "review"])

    def test_a_stop_is_not_taken_by_the_review(self):
        self.assertEqual(self.decide("idle", True, stop={"id": 1}), ["health", "review", "rotate"])


if __name__ == "__main__":
    unittest.main()
