"""Cache-aware maintenance and handoff with fake members and a controlled clock."""
from unittest.mock import patch

from test_eng import eng
from test_idle_ctx import IdleCtxBase, MIN
import loop


class WarmContext(IdleCtxBase):
    def setUp(self):
        super().setUp()
        fake = patch("loop.signs", return_value=({}, {}))
        fake.start()
        self.addCleanup(fake.stop)

    def test_work_stays_warm_until_save_then_clear(self):
        end = self.now + 60 * MIN
        self.set("ada", used=120000, user_prompt=True, cache_ends=end)
        for minutes in (10, 30, 9):
            self.round(minutes * MIN)
            self.assertEqual(self.typed_to(), [])
        self.round(MIN)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        self.round(10)
        self.assertEqual(len(self.typed_to()), 1)
        with eng.data() as db:
            loop.value(db, "saved", {"ada": dict(file=self.fresh_report(), at=self.now, session="sess-ada")})
        self.set("ada", used=125000, asked=self.now - 5, cache_ends=end)
        self.round(1)
        self.assertLess(self.now, end)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada"), "/clear"])

    def test_idle_ok_cannot_start_a_save_or_a_clear(self):
        last = self.add(only=["ben"])
        self.gets("ben", last)
        self.finish_fresh("ben", last)
        for who in ("ada", "ben"):
            eng.idle_ok("lead", who, self.hhmm_at(40 * MIN), "waiting")
            self.set(who, used=120000, cache_ends=self.now + 3600)
        self.round(5)
        self.round(20 * MIN)
        self.assertEqual(self.typed, [])

    def test_estimated_cache_and_missing_metrics(self):
        self.set_limits(cache_minutes={"red": 60})
        self.set("ada", used=120000, user_prompt=True)
        self.set("ben", used=0, context_unknown=True, user_prompt=True)
        self.set("cleo", used=120000, user_prompt=False)
        self.round(40 * MIN)
        self.assertEqual(self.typed, [])
        self.round(11 * MIN)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        self.assertEqual(self.typed_to("ben"), [])
        self.assertEqual(self.typed_to("cleo"), [])

    def test_managed_free_member_keeps_warm_cache(self):
        cfg = eng.team()
        cfg["members"]["ada"]["manage_context"] = True
        eng.write(cfg)
        self.set("ada", used=1000, user_prompt=True, cache_ends=self.now + 3600)
        self.round(10 * MIN)
        self.round(30 * MIN)
        self.assertEqual(self.typed, [])
        self.round(11 * MIN)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])

    def test_no_reset_of_fresh_session_even_for_handoff(self):
        self.set("ada", used=150000, session_started_at=self.now, user_prompt=False,
                 cache_ends=self.now + 8 * MIN)
        self.round()
        self.add(only=["ada"])
        self.round(loop.REMIND)
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])

    def test_only_chosen_member_prepares_for_work_after_forty_minutes(self):
        cfg = eng.team()
        cfg["members"]["eve"] = dict(name="eve", group="blue", levels=["low"], pane="%5")
        for m in cfg["members"].values():
            m["context"] = 110000
        eng.write(cfg)
        for who in cfg["members"]:
            task = self.add(only=[who])
            self.gets(who, task)
            self.finish_fresh(who, task)
            self.set(who, used=120000, cache_ends=self.now + 3600)
        self.round(40 * MIN)
        self.assertEqual(self.typed, [])
        task = self.add()
        self.round(1)
        with eng.data() as db:
            chosen, = loop.value(db, "ready_assignments")
        self.assertEqual(self.typed, [(cfg["members"][chosen]["pane"], "/clear")])
        self.set(chosen, ago=loop.REMIND, session="new", user_prompt=False)
        self.round(1)
        self.assertEqual(self.typed_to(chosen), ["/clear", loop.line("next", chosen)])
        self.gets(chosen, task)

    def test_chosen_continuation_uses_current_session_even_near_expiry(self):
        last = self.add(only=["ada"])
        self.gets("ada", last)
        self.finish_fresh("ada", last)
        cfg = eng.team()
        cfg["members"]["ada"]["context"] = 110000
        eng.write(cfg)
        follow = self.add(only=["ada"], continues=last)
        self.set("ada", ago=40 * MIN, used=140000, cache_ends=self.now + 6 * MIN)
        self.round()
        self.assertEqual(self.typed_to(), [loop.line("next", "ada")])
        self.gets("ada", follow)

    def test_unknown_expiry_keeps_the_cost_and_idle_guards(self):
        eng.idle_ok("lead", "ada", self.hhmm_at(30 * MIN), "waiting")
        self.set("ada", used=60000, user_prompt=True)
        self.set("ben", used=0, context_unknown=True, user_prompt=True)
        self.round(9 * MIN)
        self.assertEqual(self.typed, [])
        self.round(MIN)
        self.assertEqual(self.typed_to(), [loop.line("save", "ada")])
        self.assertEqual(self.typed_to("ben"), [])

    def test_expired_context_does_not_start_idle_maintenance(self):
        last = self.add(only=["ada"])
        self.gets("ada", last)
        self.finish_fresh("ada", last)
        self.set("ada", used=120000, ago=3600, cache_ends=self.now)
        self.round()
        self.assertEqual(self.typed, [])
