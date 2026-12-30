"""Real work is tied to the member's session, not to its context size."""
import time
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
from domain.notice import notice
from engine import session_activity
from store import loop_notices
from store.state import value
import loop


class SessionActivity(FakeLive):
    def setUp(self):
        super().setUp()
        self.no_work("s1")

    def no_work(self, session, **more):
        self.set("ada", session=session, **{"user_prompt": False, **more})

    def look(self, passed=60, **more):
        """Advance the clock, observe through a real round, and judge what the round saved."""
        if more:
            self.no_work(more.pop("session", "s1"), **more)
        with patch("loop.judge", return_value=[]):
            self.round(passed)
        return self.fresh()

    def fresh(self, **changes):
        with eng.data() as db:
            return session_activity.fresh(db, "ada", {**value(db, "states")["ada"], **changes})

    def sent(self, kind):
        with eng.data() as db:
            key = f"{kind} {time.time()}"
            loop_notices.insert(db, time.time(), notice("ACT", key, "ada", None, "", "", kind))
            loop_notices.mark_typed(db, loop_notices.by_key(db, key)["id"], time.time())

    def without_id(self, **more):
        self.set("ada", **{"user_prompt": False, **more})
        self.states[eng.team()["members"]["ada"]["pane"]].pop("session")

    def test_housekeeping_is_fresh_at_any_size(self):
        for used in (20_000, 55_000, 60_000, 120_000):
            self.assertIs(self.look(used=used, asked=self.now, wrote=self.now), True)
        self.assertIn("NO TASK FITS", eng.next_task("ada"))
        self.sent("next")
        with patch("loop.session_of", return_value={"session": "s1"}):
            loop.save("ada", self.file)
        self.set("ada", "busy", session="s1", user_prompt=False)
        self.assertIs(self.look(), True)
        self.assertIs(self.look(state="idle"), True)

    def test_saving_or_deferring_a_carried_task_is_housekeeping(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.look()
        self.assertIs(self.look(session="s2"), True)
        with patch("loop.session_of", return_value={"session": "s2"}):
            loop.save("ada", self.file)
            self.assertIs(self.look(), True)
            eng.later("ada", task, "now", self.file)
        self.assertIs(self.look(), True)

    def test_task_before_the_first_observation(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.assertIs(self.look(used=20_000), False)

    def test_start_time_excludes_older_work(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.done("ada", task)
        self.assertIs(self.look(session_started_at=self.now + 30), True)
        self.assertIs(self.look(session_started_at=self.now + 30.0), True)

    def test_each_work_event_counts(self):
        task = self.add(only=["ada"])
        self.look()

        def until():
            return eng.until("ada", task, self.file, ["ready"], "23:59")

        def answer():
            return eng.answer("lead", task, "go on")
        for name, event in (("start", lambda: self.gets("ada", task)), ("continued", lambda: self.gets("ada", task)),
                            ("report", lambda: self.done("ada", task, "GREEN")), ("wait", until),
                            ("question", lambda: self.done("ada", task, "QUESTION")), ("answer", answer)):
            with self.subTest(name):
                self.sent("clear")
                self.now += 1
                self.assertIs(self.look(session=f"before {name}"), True)
                self.now += 1
                event()
                self.assertIs(self.look(), False)

    def test_prompt_is_kept_without_its_text(self):
        self.assertIs(self.look(user_prompt=True, used=20_000), False)
        self.assertIs(self.look(user_prompt=False), False)
        self.assertIs(self.look(user_prompt="private words"), False)
        with eng.data() as db:
            self.assertNotIn("private words", "\n".join(db.iterdump()))

    def test_unknown_prompt_is_not_fresh(self):
        self.look()
        self.assertIsNone(self.fresh(user_prompt=None))
        self.assertIsNone(self.fresh(session=None))
        self.assertIs(self.fresh(user_prompt=True), False)

    def test_missing_readings_keep_work(self):
        self.look(user_prompt=True)
        self.set("ada", "gone")
        self.states[eng.team()["members"]["ada"]["pane"]].pop("session")
        self.assertIs(self.look(), False)
        self.assertIs(self.look(user_prompt=False), False)

    def test_new_session_drops_old_work_and_old_session_keeps_it(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.done("ada", task)
        self.assertIs(self.look(), False)
        self.assertIs(self.fresh(session="s2"), True)               # before a round has saved the change
        self.assertIs(self.look(session="s2"), True)
        self.assertIs(self.look(session="s1"), False)               # resumed
        with eng.data() as db:                                      # reassigned to another member
            self.assertIs(session_activity.fresh(db, "bob", {"session": "s1", "user_prompt": False}), False)

    def test_work_between_two_sessions_needs_a_known_start(self):
        task = self.add(only=["ada"])
        self.look()
        self.now += 10
        self.gets("ada", task)
        self.assertIsNone(self.look(session="s2"))
        self.assertIsNone(self.look())
        self.assertIs(self.fresh(session_started_at=self.now - 5), True)
        self.assertIs(self.fresh(session_started_at=self.now - 125), False)

    def test_report_then_switch_before_next_observation_keeps_the_reporting_session_used(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        self.assertIs(self.look(), False)
        self.now += 1
        self.assertIs(self.look(session="s2", session_started_at=self.now), True)
        self.now += 1
        self.done("ada", task, "GREEN")
        self.now += 1
        self.assertIs(self.look(session="s3", session_started_at=self.now), True)
        self.assertIs(self.look(session="s2"), False)
        with eng.data() as db:
            self.assertIs(session_activity.fresh(db, "ben", {"session": "s2", "user_prompt": False}), False)

    def test_evidence_round_trips_existing_storage_and_read_only_checks_do_not_mutate_it(self):
        with eng.data() as db:
            original = {"members": {"ada": {"work": self.now}}, "worked": []}
            value(db, "session_work", original)
            states = {"ada": dict(session="one", user_prompt=False)}
            self.assertIs(session_activity.fresh(db, "ada", states["ada"]), False)
            self.assertEqual(value(db, "session_work"), original)
            session_activity.observe(db, states, self.now)
            self.assertEqual(value(db, "session_work"), {
                "members": {"ada": dict(session="one", agent=None, start=0, floor=0, seen=self.now,
                                         known=False, prompted=False, work=self.now)},
                "worked": ["one"]})

    def test_clear_dates_the_new_session(self):
        task = self.add(only=["ada"])
        self.look()
        self.now += 10
        self.sent("clear")
        self.assertIs(self.look(0), True)                           # sent is not confirmed
        self.now += 5
        self.gets("ada", task)
        self.assertIs(self.look(session="s2"), False)

    def test_sent_clear_does_not_erase_work(self):
        self.look(user_prompt=True)
        self.now += 1
        self.sent("clear")
        self.assertIs(self.look(user_prompt=False), False)

    def test_verified_reset_without_an_id(self):
        def confirmed():
            with eng.data() as db:
                value(db, "clear_contexts", {"ada": {"typed": self.now, "used": 9, "confirmed": self.now}})

        def rotated():
            with eng.data() as db:
                value(db, "idle_rotation", {"ada": {"phase": "cleared", "key": "k", "at": self.now, "epoch": self.now}})

        def assumed():
            with eng.data() as db:
                value(db, "idle_rotation", {"ada": {"phase": "cleared", "at": self.now, "epoch": self.now}})
        for reset, expected in ((lambda: self.sent("clear"), False), (assumed, False), (confirmed, True),
                                (rotated, True), (lambda: self.sent("restart"), True)):
            with self.subTest(reset=reset):
                self.without_id(user_prompt=True)
                self.assertIs(self.look(), False)
                self.now += 10
                reset()
                self.without_id()
                self.assertIs(self.look(), expected)

    def test_start_time_without_an_id(self):
        begun = self.now
        self.without_id(user_prompt=True, session_started_at=begun)
        self.assertIs(self.look(), False)
        self.without_id(session_started_at=begun + 1)               # a recomputed process age
        self.assertIs(self.look(), False)
        self.without_id(session_started_at=self.now + 30)
        self.assertIs(self.look(), True)

    def test_another_assistant_is_another_session(self):
        self.without_id(user_prompt=True)
        self.assertIs(self.look(), False)
        with eng.data() as db:
            self.assertIs(session_activity.fresh(db, "ada", {"agent": "codex", "user_prompt": False}), True)
