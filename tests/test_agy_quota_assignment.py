"""Gemini quota in the ordinary READY matcher and handoff picker."""
from unittest.mock import patch

from test_agy_quota_view import DAY, NOW, quota
from test_eng import Case, eng
from domain import agy_quota
from domain.notice import notice
from engine import ready_assignment
from store import loop_notices
from store.state import SERVER_PIN, value
import loop


class QuotaAssignment(Case):
    def setUp(self):
        super().setUp()
        self.now = NOW
        clock = patch("time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.cfg = eng.team()
        self.cfg["members"] = {who: self.cfg["members"][who] for who in ("ada", "ben")}
        self.cfg["members"]["ada"].update(agent="agy", seniority="principal", send=["example"],
                                          answer_send=["example"])
        self.cfg["members"]["ben"].update(seniority="senior", levels=self.cfg["levels"])
        eng.write(self.cfg)
        self.states = {who: {"state": "idle", "since": self.now - 900} for who in self.cfg["members"]}
        with eng.data() as db:
            value(db, "mode", "live")

    def assign(self, reading):
        self.states["ada"]["agy_quota"] = reading
        with eng.data() as db:
            value(db, "states", self.states)
            return {who: task["id"] for who, task in loop.assign_ready(db, self.cfg, self.states, self.now).items()}

    def clear_choices(self):
        with eng.data() as db:
            value(db, ready_assignment.KEY, {})

    def test_forecast_beats_rank_when_a_healthy_idle_peer_fits(self):
        task = self.add(level="high")
        self.assertEqual(self.assign(quota(weekly=90)), {"ada": task})
        self.clear_choices()
        self.assertEqual(self.assign(quota()), {"ben": task})
        self.clear_choices()
        self.assertNotIn("YOUR TASK", eng.next_task("ada"))
        self.gets("ben", task)

    def test_matches_two_tasks_without_stranding_only_work(self):
        task = self.add()
        only = self.add(only=["ben"])
        self.assertEqual(self.assign(quota()), {"ada": task, "ben": only})

    def test_forecast_never_bypasses_minimum_seniority(self):
        task = self.add(level="high", seniority="principal")
        self.assertEqual(self.assign(quota()), {"ada": task})

    def test_warning_keeps_the_only_or_only_eligible_member(self):
        explicit = self.add(only=["ada"])
        self.assertEqual(self.assign(quota()), {"ada": explicit})
        self.gets("ada", explicit)
        self.done("ada", explicit)
        task = self.add(never=["ben"], level="high")
        self.assertEqual(self.assign(quota()), {"ada": task})
        self.clear_choices()
        self.edit(task, never=[])
        for state in ("busy", "shell"):
            with self.subTest(state=state):
                self.states["ben"]["state"] = state
                self.assertEqual(self.assign(quota()), {"ada": task})
                self.clear_choices()

    def test_exhaustion_blocks_new_work_until_reset_or_a_positive_reading(self):
        task = self.add(only=["ada"])
        for reading in (quota(five=0), quota(weekly=0), dict(five=0, at=NOW)):
            with self.subTest(reading=reading):
                self.assertEqual(self.assign(reading), {})
                self.assertIn("Gemini quota exhausted", eng.next_task("ada"))
        self.now = NOW + 3600
        self.assertEqual(self.assign(quota(five=0)), {"ada": task})
        self.clear_choices()
        self.now = NOW
        self.assertEqual(self.assign(quota(weekly=0)), {})
        self.now += 1
        self.assertEqual(self.assign(quota(weekly=0.1, at=self.now)), {"ada": task})

    def test_explicit_task_request_and_active_work_are_not_quota_gated(self):
        task = self.add(only=["ada"])
        self.assertEqual(self.assign(quota(five=0)), {})
        self.assertIn(f"Task {task} ", eng.next_task("ada", task))
        self.assertEqual(self.assign(quota(weekly=0)), {})
        self.assertIn(f"Task {task} ", eng.next_task("ada"))

    def test_timed_preparation_skips_an_exhausted_member(self):
        task = self.add(level="high", not_before=eng.hm(self.now + 120).split()[-1])
        self.states["ada"]["agy_quota"] = quota(five=0)
        with eng.data() as db:
            loop.prepare_timed(db, self.cfg, self.states, self.now, lambda *args: None)
            self.assertEqual(value(db, "reservations")[str(task)]["member"], "ben")

    def test_unknown_expired_and_future_readings_are_not_exhaustion(self):
        task = self.add(only=["ada"])
        for reading in (dict(five=0), dict(weekly=0, at=NOW - 7 * DAY), quota(five=0, five_reset=NOW),
                        quota(weekly=0, age=-1), quota(weekly=0, age=4 * DAY), quota(five=float("nan"))):
            with self.subTest(reading=reading):
                self.assertEqual(self.assign(reading), {"ada": task})
                self.clear_choices()

    def test_newest_account_windows_apply_to_both_members_and_the_pinned_lead(self):
        self.cfg["meta"]["lead_panes"] = {"lead": "%9"}
        self.states["ben"]["agy_quota"] = quota(account="shared", weekly=90, age=2)
        self.add(level="high")
        with eng.data() as db:
            value(db, SERVER_PIN, ["1", "2"])
            value(db, "lead_context", {"server": ["1", "2"], "panes": {
                "lead": {"pane": "%9", "agy_quota": dict(account="shared", five=0, at=NOW)}}})
        self.assertEqual(self.assign(quota(account="shared", age=1)), {})
        with eng.data() as db:
            lead = value(db, "lead_context")
            lead["panes"]["lead"]["agy_quota"]["five"] = 1
            value(db, "lead_context", lead)
        self.assertIn("ada", self.assign(quota(account="shared", age=1)))

    def test_kept_warning_does_not_churn_and_exhaustion_protects_only_in_flight_work(self):
        task = self.add(level="high")
        self.assertEqual(self.assign(quota(weekly=90)), {"ada": task})
        self.assertEqual(self.assign(quota()), {"ada": task})
        self.assertEqual(self.assign(quota(five=0)), {"ben": task})
        self.clear_choices()
        self.assertEqual(self.assign(quota(weekly=90)), {"ada": task})
        with eng.data() as db:
            loop_notices.insert(db, self.now, notice("ACT", "save fixture", "ada", None, "example save", "", "save"))
            loop_notices.mark_typed(db, loop_notices.by_key(db, "save fixture")["id"], self.now)
        self.assertEqual(self.assign(quota(five=0)), {"ada": task})
        with eng.data() as db:
            key = ready_assignment.key(db, "ada", task, "next fixture")
            loop_notices.insert(db, self.now, notice("ACT", key, "ada", task, "example handoff", "", "next"))
            loop_notices.mark_typed(db, loop_notices.by_key(db, key)["id"], self.now)
        self.now += eng.picker.assignment_grace + 1
        self.assertEqual(self.assign(quota(five=0)), {"ada": task})
        self.gets("ada", task)
        self.assertIn(f"Task {task} ", eng.next_task("ada"))

    def test_partial_observations_keep_the_known_window_in_the_same_pane(self):
        scope = [["1", "2"], "%1", None]
        before = {"agy_quota": quota(account="shared", five=0), "_agy_quota_scope": scope}
        state = {"agy_quota": {"account": "shared", "weekly": 90, "at": NOW + 1}}
        agy_quota.retain(state, before, scope, NOW + 1)
        self.assertTrue(agy_quota.exhausted(state["agy_quota"], NOW + 1))
        unset = {}
        agy_quota.retain(unset, state, scope, NOW + 2)
        self.assertTrue(agy_quota.exhausted(unset["agy_quota"], NOW + 2))
        replacement = {}
        agy_quota.retain(replacement, unset, [scope[0], scope[1], 1], NOW + 2)
        self.assertNotIn("agy_quota", replacement)
        positive = {"agy_quota": {"account": "shared", "five": 1, "at": NOW + 2}}
        agy_quota.retain(positive, unset, scope, NOW + 2)
        self.assertFalse(agy_quota.exhausted(positive["agy_quota"], NOW + 2))
