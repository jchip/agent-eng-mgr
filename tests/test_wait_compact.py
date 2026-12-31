"""Policy tests using durable state in an isolated temporary team."""

import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from test_eng import Case, eng
from domain.notice import notice
from engine import wait_compact
from store import loop_notices
from store.db import put
from store.state import value


class WaitCompact(Case):
    def setUp(self):
        super().setUp()
        self.start = self.now = time.time()
        clock = patch("time.time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.skip = Mock(return_value=False)
        preference = patch.dict(sys.modules, {"engine.wait_preference": SimpleNamespace(skip=self.skip)})
        preference.start()
        self.addCleanup(preference.stop)
        self.cfg = eng.team()
        self.state = dict(state="idle", since=self.start, session="sample", used=1200,
                          session_started_at=self.start - 20, user_prompt=True)

    def work(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        return task

    def at(self, elapsed):
        self.now = self.start + elapsed
        return self.now

    def clock_at(self, elapsed):
        return time.strftime("%H:%M", time.localtime(self.start + elapsed))

    def review(self, elapsed, *, ready=None, **state):
        now = self.at(elapsed)
        s = {**self.state, **state}
        with eng.data() as db:
            result = []

            def types(what, key, task, text):
                self.assertEqual((what, task), ("compact", None))
                self.assertTrue(key.startswith(wait_compact.PREFIX))
                self.assertTrue(wait_compact.permits(db, self.cfg, "ada", s, now, key))
                loop_notices.insert(db, now, notice("ACT", key, "ada", task, text, "", what))
                result.append(key)
                return True

            member = SimpleNamespace(db=db, cfg=self.cfg, who="ada", s=s, now=now, types=types,
                                     pending_stop=lambda *_: (None, None), ready_task=lambda: ready)
            self.assertEqual(wait_compact.review(member), bool(result))
            return result[0] if result else None

    def accepted(self, key, **state):
        with eng.data() as db:
            return wait_compact.permits(db, self.cfg, "ada", {**self.state, **state}, self.now, key)

    def protected(self):
        with eng.data() as db:
            return wait_compact.protected(db, self.cfg, "ada", self.state, self.now)

    def change(self, key, data):
        with eng.data() as db:
            value(db, key, data)

    def sent(self, key):
        with eng.data() as db:
            loop_notices.mark_typed(db, loop_notices.by_key(db, key)["id"], self.now)

    def test_agent_thresholds_follow_cache_and_group_override(self):
        member = self.cfg["members"]["ada"]
        group = member["group"]
        for agent, override, cache, expected in (
            ("claude", None, None, (2700, 3600)), ("codex", None, None, (1350, 1800)),
            ("agy", None, None, (180, 300)), ("agy", 60, None, (180, 300)),
            ("agy", 1, None, (45, 60)), ("agy", None, 200, (150, 200)),
            ("codex", 20, None, (900, 1200)), ("claude", 60, 800, (600, 800)),
        ):
            with self.subTest(agent=agent, override=override, cache=cache):
                member["agent"] = agent
                self.cfg["limits"]["cache_minutes"] = {group: override} if override else {}
                self.assertEqual(wait_compact.timing(self.cfg, "ada", {"cache_ends": cache}, 0), expected)

    def test_free_member_stays_out_of_wait_policy(self):
        self.change("idle_ok", {"ada": dict(since=self.start, until=self.start + 3500)})
        self.assertIsNone(self.review(2700))
        self.assertFalse(self.protected())
        with eng.data() as db:
            self.assertIsNone(value(db, wait_compact.STATE))

    def test_question_uses_report_time_and_answer_invalidates_queued_compact(self):
        task = self.work()
        self.at(120)
        eng.report("ada", task, "QUESTION", "Which option?")
        self.assertTrue(self.protected())
        self.assertIsNone(self.review(2819))
        key = self.review(2820)
        self.assertTrue(key)
        self.skip.assert_called_with(ANY, "ada", task)
        self.assertEqual(self.task(task)["state"], "WAITS")
        eng.answer("lead", task, "First option")
        self.assertFalse(self.accepted(key))
        self.assertIsNone(self.review(2820))

    def test_until_wait_can_opt_out_and_a_match_invalidates_it(self):
        task = self.work()
        self.at(120)
        eng.until("ada", task, self.file, ["ready"], self.clock_at(3600))
        self.skip.return_value = True
        self.assertIsNone(self.review(2820))
        self.assertTrue(self.protected())
        self.skip.return_value = False
        key = self.review(2821)
        self.assertTrue(key)
        with eng.data() as db:
            waits = value(db, "untils")
            waits[str(task)]["ended"] = "matched"
            value(db, "untils", waits)
        self.assertFalse(self.accepted(key))
        self.assertFalse(self.protected())

    def test_lead_marked_wait_uses_state_edit_time(self):
        task = self.work()
        self.at(100)
        self.edit(task, state="WAITS")
        self.at(500)
        self.edit(task, title="updated task")
        self.assertTrue(self.protected())
        self.assertIsNone(self.review(2799))
        self.assertTrue(self.review(2800))

    def test_observed_cache_sets_the_usable_window(self):
        self.work()
        self.state["cache_ends"] = self.start + 800
        self.assertIsNone(self.review(0, state="waiting"))
        self.assertIsNone(self.review(599))
        key = self.review(600)
        self.assertTrue(key)
        self.at(800)
        self.assertFalse(self.accepted(key))
        self.assertIsNone(self.review(800))

    def test_timed_wait_is_distinct_from_later_and_ends_at_its_deadline(self):
        task = self.work()
        self.at(120)
        eng.report("ada", task, "QUESTION", "WAIT " + self.clock_at(3600), self.file)
        self.assertEqual(self.task(task)["state"], "READY")
        key = self.review(2820)
        self.assertTrue(key)
        self.at(self.task(task)["not_before"] - self.start)
        self.assertFalse(self.accepted(key))
        self.assertFalse(self.protected())
        self.gets("ada", task)
        os.utime(self.file, (self.now, self.now))
        with patch("loop.session_of", return_value=self.state):
            eng.later("ada", task, self.clock_at(7200), self.file)
        self.assertFalse(self.protected())

    def test_wait_uses_first_observation_then_survives_its_own_compact(self):
        self.work()
        self.assertIsNone(self.review(50, state="waiting", since=None))
        self.assertIsNone(self.review(2749, since=None))
        key = self.review(2750, since=None)
        self.assertTrue(key)
        self.sent(key)
        self.assertFalse(self.accepted(key, since=None))
        self.assertIsNone(self.review(2751, state="busy", since=self.start + 2751))
        self.assertIsNone(self.review(2752, since=self.start + 2752, used=300))
        self.assertIsNone(self.review(5452, since=self.start + 2752, used=300))
        self.assertIsNone(self.review(5500, state="busy", since=self.start + 5500))
        self.assertIsNone(self.review(5501, state="waiting", since=self.start + 5501))
        new = self.review(8201, since=self.start + 5501)
        self.assertTrue(new)
        self.assertNotEqual(new, key)

    def test_work_guard_and_fresh_rechecks_preserve_the_wait(self):
        task = self.work()
        self.assertIsNone(self.review(0, state="waiting"))
        self.assertIsNone(self.review(2700, ready=task))
        key = self.review(2701)
        self.assertTrue(key)
        for state in (dict(state="busy"), dict(dialog="sample"), dict(draft="text"), dict(copy_mode=True),
                      dict(quota=0), dict(session="other"), dict(used=0), dict(used=1300),
                      dict(cache_ends=self.now), dict(since=self.now), dict(asked=self.now)):
            with self.subTest(state=state):
                self.assertFalse(self.accepted(key, **state))
        self.change("timed_wakes", {"ada": "timed-result example"})
        self.assertFalse(self.accepted(key))
        self.change("timed_wakes", {})
        self.skip.return_value = True
        self.assertFalse(self.accepted(key))
        self.assertTrue(self.protected())
        self.skip.return_value = False
        self.assertTrue(self.accepted(key))
        with eng.data() as db:
            put(db, task, state="WAITS", hold="please pause")
        self.assertFalse(self.accepted(key))

    def test_ordinary_idle_work_is_neither_protected_nor_compacted(self):
        self.work()
        for elapsed in (0, 2699, 2700, 3500):
            self.assertIsNone(self.review(elapsed))
            self.assertFalse(self.protected())

    def test_empty_fresh_and_out_members_cannot_plan(self):
        eng.report("ada", self.work(), "QUESTION", "Which option?")
        self.assertIsNone(self.review(2700, used=0))
        self.assertIsNone(self.review(2700, session="new", session_started_at=self.now + 1, user_prompt=False))
        member = self.cfg["members"]["ada"]
        member["out"] = True
        self.assertIsNone(self.review(2700))
        member.pop("out")
        self.assertTrue(self.review(2700))

    def test_only_managed_external_members_can_compact_a_wait(self):
        eng.report("ada", self.work(), "QUESTION", "Which option?")
        member = self.cfg["members"]["ada"]
        member["agent"] = "codex"
        member.update(manage_context=True, send=["sample"], answer_send=["sample"])
        self.assertIsNone(self.review(1349, used=0, context_left=85))
        member["manage_context"] = False
        self.assertIsNone(self.review(1350, used=0, context_left=85))
        member["manage_context"] = True
        self.assertTrue(self.review(1350, used=0, context_left=85))
