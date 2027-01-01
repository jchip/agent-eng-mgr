"""The lead is woken at once only for what it must act on. The rest is collected, and wakes near each other are joined."""
import contextlib
from datetime import datetime
import io
import json
import time
import unittest
from unittest import mock

import test_wake_lead_1161
from test_eng import eng
from test_loop import Loop
from engine import lead_reset_state
from store.timed import TimedRepo
import lead_wake
import loop

MIN = 60


def limit(**limits):
    cfg = eng.team()
    cfg.setdefault("limits", {}).update(limits)
    eng.config("lead", json.dumps(cfg))


@contextlib.contextmanager
def near_midnight(case):
    """It is 23:50 for the test, also for a plain time.localtime()."""
    day, real = time.localtime(case.now), time.localtime
    case.now = time.mktime((*day[:2], day[2] + 1, 23, 50, 0, 0, 0, -1))
    with mock.patch("time.localtime", lambda *at: real(*(at or (case.now,)))):
        yield


class Marks(Loop):
    def report(self, state, priority=3):
        no = self.add(priority=priority)
        self.gets("ada", no)
        self.done("ada", no, state, f"result of {state}")
        return self.round(15)

    def test_failures_and_questions_come_at_once_and_take_the_routine_along(self):
        self.assertEqual(self.report("DONE"), [])
        for state in ("RED", "QUESTION"):
            with self.subTest(state):
                got = self.report(state)
                self.assertEqual([n[0] for n in got], ["NOW"])
                self.assertIn(f"decide: ada task", got[0][3])
                self.assertIn(f"result of {state}", got[0][3])
                self.assertEqual("result of DONE" in got[0][3], state == "RED")

    def test_first_nogo_comes_at_once(self):
        work = self.add(priority=3, only=["ada"], needs_look=True, look_by=["ben"])
        eng.next_task("ada", work)
        self.done("ada", work)
        self.round()
        eng.next_task("ben", work + 1)
        eng.report("ben", work + 1, "NOGO", "a gap", self.file)
        self.assertIn("decide: ben", self.round(15)[0][3])

    def test_a_done_that_priority_1_waits_for_is_still_routine(self):
        first = self.add(priority=2)
        self.add(priority=1, after=[first], only=["ben"])
        self.gets("ada", first)
        self.done("ada", first)
        self.assertEqual(self.round(200), [])
        self.assertEqual(self.round(15 * MIN), [])

    def test_the_interval_is_settable_checked_and_survives_a_restart(self):
        for bad in (0, "20"):
            with self.assertRaises(eng.No):
                limit(lead_summary_minutes=bad)
        for minutes in (None, 20, 45):
            with self.subTest(minutes):
                if minutes:
                    limit(lead_summary_minutes=minutes)
                self.assertEqual(self.report("DONE"), [])
                loop.ME = "another process"             # all that is collected is in the database
                self.now += loop.LEAD_QUIET
                self.assertEqual(self.round((minutes or 30) * MIN - loop.LEAD_QUIET - 30), [])
                got = self.round(30)
                self.assertEqual(len(got), 1)
                self.assertIn("know: ada task", got[0][3])

    def test_a_summary_joins_a_schedule_of_the_lead_but_never_waits_long(self):
        for owner, delay, waits in (("lead", 60, True), ("ada", 60, False), ("lead", 120, False)):
            with self.subTest(owner=owner, delay=delay):
                self.report("DONE")
                self.now += 30 * MIN - 1
                with eng.data() as db:
                    item = TimedRepo(db).add("schedule", "sample", owner, self.now + 1 + delay, {})
                self.assertEqual(self.round(1) == [], waits)
                if waits:
                    with eng.data() as db:
                        TimedRepo(db).advance(dict(id=item, spec={}), self.now + 95)
                    self.assertEqual(len(self.round(90)), 1)
                with eng.data() as db:
                    TimedRepo(db).change(item, "cancelled")


class Free(Loop):
    def setUp(self):
        super().setUp()
        self.now += loop.LEAD_QUIET + 10

    def idle(self, *who):
        for w in who:
            self.set(w, "idle", loop.FREE_WAIT)

    def test_a_free_member_without_fitting_work_comes_at_once_even_when_others_have_work(self):
        for _ in range(3):
            self.add(level="high", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET + 10
        self.idle("cleo")
        self.assertIn("cleo free", self.round()[0][3])
        self.assertIn("free without fitting work: cleo", self.log())

    def test_no_give_work_when_work_fits_even_if_it_cannot_be_typed_yet(self):
        self.add(level="low", only=["cleo"])
        self.now += loop.LEAD_QUIET + 10
        self.set("cleo", "idle", loop.FREE_WAIT, draft=True)
        with mock.patch("loop.never_type", return_value="its input line has text"):
            self.assertFalse([n for n in self.round(60) if "cleo free" in n[3]])
            with eng.data() as db:
                free, skipped = loop.free_members_info(db, eng.team(), loop.value(db, "states"), self.now)
        self.assertNotIn("cleo", [f["who"] for f in free])
        self.assertIn("cleo", [who for who, _ in skipped])

    def test_an_unchanged_free_member_is_not_repeated_but_a_new_option_is(self):
        self.idle("cleo")
        self.assertEqual(len(self.round()), 1)
        for _ in range(6):
            self.assertEqual(self.round(loop.FREE_AGAIN), [])
        self.add("sample option", level="low", only=["ada"], priority=3)
        self.now += loop.LEAD_QUIET
        self.assertIn("sample option", self.round(10)[0][3])
        self.assertEqual(self.round(loop.FREE_AGAIN), [])

    def test_a_member_that_worked_in_between_is_new_again(self):
        self.idle("cleo")
        self.assertEqual(len(self.round()), 1)
        self.gets("cleo", no := self.add(level="low", only=["cleo"]))
        self.set("cleo", "busy", wrote=self.now)
        self.assertEqual(self.round(loop.SETTLE + 60), [])
        self.done("cleo", no)
        self.now += loop.LEAD_QUIET
        self.idle("cleo")
        self.assertIn("cleo free", self.round()[0][3])

    def test_quiet_idle_ok_and_out_stay_silent(self):
        limit(quiet=f"{eng.hm(self.now - 3600).split()[-1]}-{eng.hm(self.now + 3600).split()[-1]}")
        self.idle("cleo")
        self.assertEqual(self.round(), [])
        limit(quiet=f"{eng.hm(self.now + 7200).split()[-1]}-{eng.hm(self.now + 10800).split()[-1]}")
        eng.idle_ok("lead", "cleo", eng.hm(self.now + 1200).split()[-1], "waits")
        self.assertEqual(self.round(), [])
        eng.idle_ok("lead", "cleo", off=True)
        self.assertEqual(len(self.round()), 1)

    def test_quiet_and_idle_ok_work_across_midnight(self):
        with near_midnight(self):
            self.test_quiet_idle_ok_and_out_stay_silent()

    def test_a_question_of_the_free_member_itself_is_not_told_twice(self):
        self.gets("ada", no := self.add(only=["ada"]))
        eng.report("ada", no, "QUESTION", "which one?")
        self.assertEqual(len(self.round()), 1)
        self.now += loop.LEAD_QUIET
        self.idle("ada")
        self.assertEqual(self.round(), [])

    def test_routine_left_after_the_member_got_work_waits_for_the_interval(self):
        self.gets("ada", no := self.add(only=["ada"]))
        self.done("ada", no)
        self.now += loop.LEAD_QUIET
        self.idle("cleo")
        self.assertIn("cleo free", self.round()[0][3])
        waiting = lead_wake.LeadWake.waiting_notices
        with eng.data() as db:
            self.assertEqual(waiting(db, self.now)[0], 1)
        self.gets("cleo", self.add(level="low", only=["cleo"]))
        with eng.data() as db:
            self.assertEqual(waiting(db, self.now)[0], 0)
            self.assertEqual(waiting(db, self.now + 31 * MIN)[0], 1)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            eng.main(["notices", "--from", "lead", "--json"])
        note, = json.loads(out.getvalue())
        self.assertIn("know: ada", note["text"])
        self.assertNotIn("give work", note["text"])

    def test_a_failure_told_with_a_free_member_stays_urgent_when_that_member_got_work(self):
        self.gets("ada", no := self.add(only=["ada"]))
        self.now += loop.LEAD_QUIET
        self.idle("cleo")
        self.done("ada", no, "RED", "a fault")
        self.assertIn("cleo free", self.round()[0][3])
        self.gets("cleo", self.add(level="low", only=["cleo"]))
        with eng.data() as db:
            loop.refresh_checkin(db, eng.team(), self.now, delivering=True)
            row, = db.execute("SELECT mark, text FROM notice WHERE told IS NULL").fetchall()
        self.assertEqual(row[0], "NOW")
        self.assertIn("a fault", row[1])

    def test_aem_wait_keeps_that_routine_for_the_interval_too(self):
        self.gets("ada", no := self.add(only=["ada"]))
        self.done("ada", no)
        self.now += loop.LEAD_QUIET
        self.idle("cleo")
        self.assertEqual(len(self.round()), 1)
        self.gets("cleo", self.add(level="low", only=["cleo"]))
        with eng.data() as db:
            loop.refresh_checkin(db, eng.team(), self.now, delivering=True)
            self.assertEqual(db.execute("SELECT mark FROM notice WHERE told IS NULL").fetchall()[0][0], "LATER")


class Joined(test_wake_lead_1161.PartALeadWakeUnit):
    def reads(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            eng.main(["notices", "--from", "lead"])
        return out.getvalue()

    def test_wakes_within_90_seconds_are_joined_and_nothing_is_lost(self):
        self.assertTrue(lead_wake.LeadWake.due({}, 10))
        self.add_lead_notice("first")
        self.run_round()
        self.assertEqual(len(self.typed), 1)                    # the first one never waits
        self.reads()
        for n, later in enumerate((15, 30, 44)):
            self.add_lead_notice(f"urgent {n}", ago=0, text=f"urgent item {n}")
            self.run_round(later)
            self.assertEqual(len(self.typed), 1)
        self.run_round(1)
        self.assertEqual(len(self.typed), 2)
        text = self.reads()
        for n in range(3):
            self.assertIn(f"urgent item {n}", text)
        self.run_round(200)
        self.assertEqual(len(self.typed), 2)

    def test_chain_repair_stays_out_of_summary_and_limit_joins_standalone_nogo(self):
        self.now = datetime.fromtimestamp(self.now).replace(hour=12).timestamp()  # both wakes on one local day
        work = self.add(with_look="", look_rounds=2, only=["ada"], look_by=["ben"])
        self.gets("ada", work)
        self.done("ada", work, line="first build")
        look = work + 1
        self.gets("ben", look)
        self.done("ben", look, "NOGO", "first rejection")
        self.run_round()
        self.run_round(31 * MIN)
        self.assertEqual(self.typed, [])
        self.assertEqual(self.task(work)["state"], "READY")
        ordinary = self.add(only=["cleo"])
        self.gets("cleo", ordinary)
        self.done("cleo", ordinary, line="ordinary result")
        self.run_round()
        standalone = self.add(kind="look", only=["dora"])
        self.gets("dora", standalone)
        self.done("dora", standalone, "NOGO", "independent problem")
        self.run_round()
        self.assertEqual(len(self.typed), 1)
        text = self.reads()
        for phrase in ("independent problem", "ordinary result"):
            self.assertIn(phrase, text)
        for phrase in ("first build", "first rejection"):
            self.assertNotIn(phrase, text)

        self.gets("ada", work)
        self.done("ada", work, line="second build")
        self.gets("ben", look)
        self.done("ben", look, "NOGO", "still missing")
        self.run_round(89)
        self.assertEqual(self.task(work)["state"], "WAITS")
        self.assertEqual(len(self.typed), 1)
        self.run_round(1)
        self.assertEqual(len(self.typed), 2)
        text = self.reads()
        self.assertIn("limit of 2", text)
        self.assertNotIn("second build", text)
        with eng.data() as db:
            self.assertEqual(loop.value(db, "lead_wakes")["leads"]["lead"], {"notice": 2})

    def test_an_urgent_item_long_after_a_wake_never_waits(self):
        self.add_lead_notice("first")
        self.run_round()
        self.reads()
        self.run_round(91)
        self.add_lead_notice("second", ago=0)
        self.run_round()
        self.assertEqual(len(self.typed), 2)

    def test_the_time_of_the_wake_is_stored_and_a_clock_set_back_does_not_block(self):
        self.add_lead_notice("first")
        self.run_round()
        self.reads()
        with eng.data() as db:
            self.assertEqual(loop.value(db, "lead_wake")["woke_at"], self.now)
        self.add_lead_notice("second", ago=0)
        self.run_round(-3600)
        self.assertEqual(len(self.typed), 2)

    def test_a_blocked_wake_starts_no_window(self):
        self.add_lead_notice("first")
        self.run_round(type_why="the input line has text")
        self.run_round(15)
        self.assertEqual(len(self.typed), 1)

    def test_routine_notices_wake_only_after_the_interval(self):
        limit(lead_summary_minutes=20)
        with eng.data() as db:
            loop.value(db, "tmux", ["1234", "1000"])            # a new config pins the terminal again
        self.add_lead_notice("note", ago=19 * MIN, mark="LATER")
        self.run_round()
        self.assertEqual(self.typed, [])
        self.run_round(1 * MIN + 1)
        self.assertEqual(len(self.typed), 1)

    def test_retries_keep_their_times(self):
        self.add_lead_notice("first")
        for later, count in ((0, 1), (100, 1), (199, 1), (1, 2), (599, 2), (1, 3)):
            self.run_round(later)
            self.assertEqual(len(self.typed), count)


for name in dir(test_wake_lead_1161.PartALeadWakeUnit):         # they run in their own module
    if name.startswith("test_") and name not in vars(Joined):
        setattr(Joined, name, None)
del name


class Waiting(Loop):
    """aem wait ends the lead's background command, so its end is a wake too."""
    def setUp(self):
        super().setUp()
        self.after = {}
        self.start = self.now

        def sleep(seconds):
            if seconds < 1:
                return
            self.now += seconds
            for at in [at for at in self.after if at <= self.now - self.start]:
                self.put(*self.after.pop(at))
            self.beat()
        stub = mock.patch("time.sleep", sleep)
        stub.start()
        self.addCleanup(stub.stop)
        self.beat()

    def beat(self):
        with eng.data() as db:
            loop.value(db, "beat", self.now)

    def put(self, key, mark):
        with eng.data() as db:
            loop.keep(db, [loop.notice(mark, key, None, None, key, "lead")], self.now)

    def wait(self):
        got = loop.wait("lead", hours=1)
        loop.told(got)
        return [n.get("key") for n in got], self.now - self.start

    def test_reset_between_polls_stops_wait_and_leaves_the_notice_unread(self):
        def reset(seconds):
            self.now += seconds
            with eng.data() as db:
                lead_reset_state.put(db, lead_reset_state.STATE, "lead", dict(phase="clearing"))
            self.put("decision", "NOW")

        with mock.patch("time.sleep", reset):
            self.no("after aem lead-restore", self.wait)
        with eng.data() as db:
            self.assertFalse(loop.value(db, "waiter_live"))
            self.assertFalse(loop.value(db, "lead_wake"))
            loop.value(db, lead_reset_state.STATE, {})
        self.assertEqual(self.wait()[0], ["decision"])

    def test_wait_joins_what_follows_soon_and_uses_the_interval(self):
        limit(lead_summary_minutes=20)
        self.put("first", "NOW")
        self.assertEqual(self.wait(), (["first"], 0))
        self.after = {10: ("second", "NOW"), 40: ("third", "NOW"), 200: ("routine", "LATER")}
        self.assertEqual(self.wait(), (["second", "third"], 90))
        self.assertEqual(self.wait(), (["routine"], 200 + 20 * MIN))


if __name__ == "__main__":
    unittest.main()
