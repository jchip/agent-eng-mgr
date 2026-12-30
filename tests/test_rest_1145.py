"""1145: rest_minutes puts a member on rest after a task ends (DONE, RED, handed back)."""
import json, os, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop, MIN
from test_pick_1141 import with_pick
import loop


class RestConfig(Case):
    def test_rest_minutes_validation_and_example_file(self):
        with open(os.path.join(ROOT, "team.example.json"), encoding="utf-8") as f:
            ex = json.load(f)
        self.assertEqual(eng.faults(ex), [])
        self.assertEqual(ex["members"]["m1"].get("rest_minutes"), 240)

        good = eng.team()
        good["members"]["ada"]["rest_minutes"] = 240
        eng.config("lead", json.dumps(good))
        self.assertEqual(eng.team()["members"]["ada"]["rest_minutes"], 240)

        for label, val in (
            ("zero", 0),
            ("negative", -5),
            ("string", "240"),
            ("bool", True),
            ("float", 1.5),
        ):
            with self.subTest(label):
                bad = json.loads(json.dumps(good))
                bad["members"]["ada"]["rest_minutes"] = val
                self.no(r"members\.ada\.rest_minutes", eng.config, "lead", json.dumps(bad))


class RestBehavior(Loop):
    def set_rest(self, who, minutes=240):
        cfg = eng.team()
        if minutes is None:
            cfg["members"][who].pop("rest_minutes", None)
        else:
            cfg["members"][who]["rest_minutes"] = minutes
        eng.config("lead", json.dumps(cfg))

    def test_rest_after_done_blocks_new_task_until_elapsed(self):
        self.set_rest("ada", 240)
        a, b = self.add("first"), self.add("second")
        self.gets("ada", a)
        out = self.done("ada", a)
        until_hm = eng.hm(self.now + 240 * MIN)
        self.assertNotIn("YOUR TASK", out)
        self.assertIn(f"rests until {until_hm}", out)
        self.assertEqual(self.task(b)["state"], "READY")

        # eng next and eng next --task both refuse during rest.
        self.refused("ada", b, f"rests until {until_hm}")
        self.no(rf"rests until {until_hm}", eng.next_task, "ada", b)

        # Just before rest ends: still refused.
        self.now += 240 * MIN - 1
        self.refused("ada", b, f"rests until {until_hm}")

        # Once rest_minutes have passed: task is handed out.
        self.now += 1
        self.gets("ada", b)

    def test_rest_after_red_and_handed_back_and_look_outcomes(self):
        self.set_rest("ada", 60)

        # 1) RED (without --keep) starts rest.
        a, b = self.add("red job"), self.add("next job")
        self.gets("ada", a)
        self.done("ada", a, "RED", "failed")
        until1 = eng.hm(self.now + 60 * MIN)
        self.refused("ada", b, f"rests until {until1}")
        self.edit(a, state="DROPPED")
        self.now += 60 * MIN
        self.gets("ada", b)

        # 2) Handed back (eng free TASK "WHY") starts rest.
        c = self.add("third job", only=["ada"])
        eng.free_task("ada", b, "cannot continue")
        until2 = eng.hm(self.now + 60 * MIN)
        self.refused("ada", c, f"rests until {until2}")
        self.edit(b, state="DROPPED")
        self.now += 60 * MIN

        # 3) Look GO starts rest.
        work1 = self.add("ben work 1", only=["ben"], needs_look=True)
        self.assertIn(f"YOUR TASK\nTask {work1} ", eng.next_task("ben", work1))
        self.done("ben", work1)
        look1 = work1 + 1
        self.assertIn(f"YOUR TASK\nTask {look1} ", eng.next_task("ada", look1))
        out = self.done("ada", look1, "GO", "looks good")
        until3 = eng.hm(self.now + 60 * MIN)
        self.assertNotIn("YOUR TASK", out)
        self.refused("ada", c, f"rests until {until3}")
        self.now += 60 * MIN

        # 4) Look NOGO starts rest.
        work2 = self.add("ben work 2", only=["ben"], needs_look=True)
        self.assertIn(f"YOUR TASK\nTask {work2} ", eng.next_task("ben", work2))
        self.done("ben", work2)
        look2 = work2 + 1
        self.assertIn(f"YOUR TASK\nTask {look2} ", eng.next_task("ada", look2))
        out = self.done("ada", look2, "NOGO", "fix bug")
        until4 = eng.hm(self.now + 60 * MIN)
        self.assertNotIn("YOUR TASK", out)
        self.refused("ada", c, f"rests until {until4}")

    def test_non_ending_events_do_not_start_rest(self):
        self.set_rest("ada", 240)
        a, b = self.add("work"), self.add("other")
        self.gets("ada", a)

        # GREEN keeps running, no rest.
        self.done("ada", a, "GREEN", "step 1")
        self.assertIsNone(eng.rest_until_for("ada") if hasattr(eng, "rest_until_for") else eng.status()["rest"].get("ada"))

        # RED --keep keeps running, no rest.
        eng.report("ada", a, "RED", "minor issue", self.file, keep=True)
        self.assertNotIn("ada", eng.status()["rest"])

        # QUESTION offers another task and does not start rest.
        out = eng.report("ada", a, "QUESTION", "which way?")
        self.assertIn(f"Task {b} ", out)
        self.assertNotIn("ada", eng.status()["rest"])

        # Side task ending does not start rest.
        self.edit(a, state="DROPPED")
        self.edit(b, state="WAITS")
        self.edit(b, state="DROPPED")
        s = self.add("watch", side=True)
        c = self.add("real job")
        self.gets("ada", s)
        self.done("ada", s)
        self.assertNotIn("ada", eng.status()["rest"])
        self.gets("ada", c)

        # Late addition on already DONE task does not extend rest.
        self.done("ada", c)
        first_until = eng.status()["rest"]["ada"]
        self.now += 10 * MIN
        self.done("ada", c, "DONE", "extra note")
        self.assertEqual(eng.status()["rest"]["ada"], first_until)

    def test_changing_or_removing_rest_minutes_takes_effect_at_once(self):
        self.set_rest("ada", 240)
        a, b = self.add("one"), self.add("two")
        self.gets("ada", a)
        self.done("ada", a)
        self.now += 30 * MIN
        self.refused("ada", b, "rests until")

        # Shortening rest_minutes to 20 ends rest immediately (30 min elapsed).
        self.set_rest("ada", 20)
        self.assertNotIn("ada", eng.status()["rest"])
        self.gets("ada", b)

        # Removing rest_minutes while resting also ends rest immediately.
        self.set_rest("ada", 240)
        self.done("ada", b)
        c = self.add("three")
        self.refused("ada", c, "rests until")
        self.set_rest("ada", None)
        self.gets("ada", c)

    def test_answer_to_own_task_goes_through_while_resting(self):
        self.set_rest("ada", 240)
        a, b = self.add("own task"), self.add("new task")
        self.gets("ada", a)
        self.done("ada", a, "RED", "stuck")
        until_hm = eng.hm(self.now + 240 * MIN)
        self.refused("ada", b, f"rests until {until_hm}")

        # Lead answers ada's RED task -> starts immediately even though ada is resting.
        ans = eng.answer("lead", a, "use fallback")
        self.assertIn("runs again with ada", ans)
        self.assertEqual(self.task(a)["state"], "RUNNING")
        self.assertNotIn("ada", eng.status()["rest"])

        # Loop delivers next to ada for its answered running task.
        self.set("ada", "idle", 5 * MIN)
        got = self.round(loop.REMIND)
        self.assertIn(("ACT", "ada", a), [n[:3] for n in got], got)
        self.assertIn(f"YOUR TASK\nTask {a} ", eng.next_task("ada"))

    def test_answer_to_own_task_via_answer_send_while_resting(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(rest_minutes=240, state=["true"], send=["true"], answer_send=["true"])
        eng.config("lead", json.dumps(cfg))
        a, b = self.add("own task"), self.add("new task", only=["ada"])
        self.gets("ada", a)
        self.done("ada", a, "RED", "need help")

        # While resting with no answer, loop does not send b.
        self.set("ada", "idle", 5 * MIN)
        self.assertEqual([n for n in self.round() if n[0] == "ACT"], [])

        # Lead answers a -> loop immediately sends answer ACT to ada.
        eng.answer("lead", a, "do X")
        self.set("ada", "idle", 5 * MIN)
        got = self.round()
        self.assertIn(("ACT", "ada", a), [n[:3] for n in got], got)
        self.assertEqual(self.task(b)["state"], "READY")

    def test_delayed_answer_to_own_task_goes_through_pick_while_resting(self):
        self.set_rest("ada", 240)
        # Task 1 asks a question; ben holds bench so answering task 1 leaves it READY.
        blocker = self.add("holds bench", only=["ben"], machines=["bench"])
        self.gets("ben", blocker)
        q = self.add("own question", machines=["bench"])
        # Start q before bench is taken? Give q bench via edit after QUESTION, or release/take:
        self.edit(blocker, state="WAITS")
        eng.free("lead", "bench", force=True)
        self.gets("ada", q)
        eng.report("ada", q, "QUESTION", "which mode?")
        eng.free("lead", "bench", force=True)
        self.edit(blocker, state="READY")
        self.gets("ben", blocker)

        # ada completes another task -> ada is now resting.
        other = self.add("other work")
        self.gets("ada", other)
        self.done("ada", other)
        unrelated = self.add("unrelated work", only=["ada"])
        self.refused("ada", unrelated, "rests until")

        # Lead answers q while bench is busy -> q stays READY with member=ada.
        ans = eng.answer("lead", q, "mode 2")
        self.assertIn("comes first", ans)
        self.assertEqual(self.task(q)["state"], "READY")

        # ben frees bench -> q now goes through to resting ada, while unrelated does not.
        self.done("ben", blocker)
        self.gets("ada", q)
        self.assertEqual(self.task(unrelated)["state"], "READY")

    def test_reserved_timed_task_goes_through_while_resting(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")
        self.set_rest("ada", 240)
        cur = self.add("current work", priority=2, only=["ada"])
        self.gets("ada", cur)
        due_at = self.now + 3 * MIN
        due_hm = time.strftime("%H:%M", time.localtime(due_at))
        timed = self.add("scheduled job", priority=1, not_before=due_hm, only=["ada"])
        unrelated = self.add("other job", priority=1)

        # Loop reserves ada for timed task before cur finishes.
        self.set("ada", "idle", 5 * MIN)
        self.round()
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertEqual(res[str(timed)]["member"], "ada", res)

        # ada finishes cur -> starts 240-min rest. Unrelated task is refused.
        self.done("ada", cur)
        self.refused("ada", unrelated, "rests until")

        # Timed task reaches not_before -> reservation stays and loop/next delivers timed task!
        self.now = due_at + 5
        self.set("ada", "idle", 5 * MIN)
        got = self.round()
        acts = [(n[1], n[2]) for n in got if n[0] == "ACT"]
        self.assertEqual(acts, [("ada", timed)], got)
        self.gets("ada", timed)
        self.assertEqual(self.task(unrelated)["state"], "READY")

    def test_only_timed_task_reserves_resting_member_and_goes_through(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")
        self.set_rest("ada", 240)
        done_job = self.add("done work", only=["ada"])
        self.gets("ada", done_job)
        self.done("ada", done_job)

        # ada is already resting; an explicit --only ada timed task enters prepare window.
        due_at = self.now + 3 * MIN
        due_hm = time.strftime("%H:%M", time.localtime(due_at))
        timed = self.add("explicit timed", priority=1, not_before=due_hm, only=["ada"])
        self.set("ada", "idle", 5 * MIN)
        self.round()
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertEqual(res[str(timed)]["member"], "ada", res)

        self.now = due_at + 5
        self.set("ada", "idle", 5 * MIN)
        got = self.round()
        self.assertIn(("ACT", "ada", timed), [n[:3] for n in got], got)
        self.gets("ada", timed)

    def test_next_with_no_ready_tasks_reports_rests_until(self):
        self.set_rest("ada", 240)
        a = self.add("only task")
        self.gets("ada", a)
        out = self.done("ada", a)
        until_hm = eng.hm(self.now + 240 * MIN)
        self.assertIn(f"rests until {until_hm}", out)
        self.assertIn(f"rests until {until_hm}", eng.next_task("ada"))

    def test_status_shows_rests_until_hh_mm(self):
        self.set_rest("ada", 240)
        a = self.add("job 1")
        self.gets("ada", a)
        self.done("ada", a)
        until_hm = eng.hm(self.now + 240 * MIN)

        st = eng.status()
        self.assertIn("ada", st["rest"])
        scr = eng.screen(st)
        self.assertIn(f"rests until {until_hm}", scr)

        # After RED, status still shows rests until HH:MM.
        self.now += 240 * MIN
        self.assertNotIn("ada", eng.status()["rest"])
        self.assertNotIn("rests until", eng.screen(eng.status()))

        b = self.add("job 2")
        self.gets("ada", b)
        self.done("ada", b, "RED", "broken")
        until2 = eng.hm(self.now + 240 * MIN)
        self.assertIn(f"rests until {until2}", eng.screen(eng.status()))

        # After handed back, status shows rests until HH:MM.
        self.edit(b, state="DROPPED")
        self.now += 240 * MIN
        c = self.add("job 3")
        self.gets("ada", c)
        eng.free_task("ada", c, "handing back")
        until3 = eng.hm(self.now + 240 * MIN)
        self.assertIn(f"rests until {until3}", eng.screen(eng.status()))


class RestPick1141AndLeadNotices(Loop):
    def setUp(self):
        super().setUp()
        cfg = with_pick(eng.team())
        cfg["members"]["ada"]["rest_minutes"] = 240
        cfg["members"]["dora"]["rest_minutes"] = 240
        eng.config("lead", json.dumps(cfg))

    def test_resting_takes_first_counts_as_not_free_in_1141(self):
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        self.round()

        # ada finishes a task -> rests -> dora takes high task at once (not left for ada).
        w = self.add("ada work", only=["ada"])
        self.gets("ada", w)
        self.done("ada", w)

        hard = self.add("hard job", level="high")
        scr = eng.screen(eng.status())
        self.assertNotIn("left for ada", scr)
        self.gets("dora", hard)

        # Once ada's rest ends and dora is free again, ada is preferred for high again.
        self.done("dora", hard)
        self.now += 240 * MIN
        hard2 = self.add("hard job 2", level="high")
        self.refused("dora", hard2, "left for ada (takes high first)")
        self.gets("ada", hard2)

    def test_resting_first_counts_as_not_free_in_1141(self):
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        self.round()

        # dora finishes a task -> rests -> ada takes ordinary low task at once (not left for dora).
        w = self.add("dora work", only=["dora"])
        self.gets("dora", w)
        self.done("dora", w)

        easy = self.add("easy job", level="low")
        scr = eng.screen(eng.status())
        self.assertNotIn("left for dora", scr)
        self.gets("ada", easy)

    def test_resting_member_is_not_reserved_for_general_timed_task(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")
        w = self.add("ada work", only=["ada"])
        self.gets("ada", w)
        self.done("ada", w)

        # dora is free -> prepare_timed chooses dora (not resting takes_first ada).
        self.set("ada", "idle", 5 * MIN)
        self.set("dora", "idle", 5 * MIN, quota=80.0)
        due = time.strftime("%H:%M", time.localtime(self.now + 3 * MIN))
        hard = self.add("timed hard", priority=1, level="high", not_before=due)
        self.round()
        with eng.data() as db:
            res = loop.value(db, "reservations") or {}
        self.assertEqual(res[str(hard)]["member"], "dora", res)

        # Even if dora is busy on P1, a general P1 timed task does NOT wake resting ada.
        self.edit(hard, state="DROPPED")
        dora_p1 = self.add("dora p1", priority=1, only=["dora"])
        self.gets("dora", dora_p1)
        self.set("dora", "busy", 0, wrote=self.now, quota=80.0)
        due2 = time.strftime("%H:%M", time.localtime(self.now + 3 * MIN))
        hard2 = self.add("timed hard 2", priority=1, level="high", not_before=due2)
        self.round(60)
        with eng.data() as db:
            res2 = loop.value(db, "reservations") or {}
        self.assertNotIn(str(hard2), res2, res2)

    def test_resting_member_not_reported_to_lead_as_free(self):
        # Take ben and cleo out so only ada and dora are active.
        eng.out("lead", "ben", "away")
        eng.out("lead", "cleo", "away")
        # dora is busy; ada finishes a task and rests for 240 min.
        dw = self.add("dora work", only=["dora"])
        self.gets("dora", dw)
        aw = self.add("ada work", only=["ada"])
        self.gets("ada", aw)
        self.done("ada", aw)

        self.set("dora", "busy", 0, wrote=self.now, quota=80.0)
        self.set("ada", "idle", 0)
        # Clear any DONE notice in batch first.
        self.round(loop.LATER + 60)

        # Advance 10 min, then 35 min (past FREE_WAIT and LATER): ada must NEVER be reported free!
        got1 = self.round(10 * MIN)
        got2 = self.round(35 * MIN)
        for got in (got1, got2):
            for n in got:
                self.assertNotIn("ada free", n[3], got)
                self.assertNotIn("free: ada", n[3], got)
                self.assertNotIn("half team free", n[3], got)

        with eng.data() as db:
            free_list, _ = loop.free_members_info(db, eng.team(), {"ada": {"state": "idle", "since": self.now - 3600, "used": 0}}, self.now)
            self.assertEqual(free_list, [])
            self.assertIsNone(loop.thin_list_info(db, eng.team(), {"ada": {"state": "idle", "since": self.now - 3600, "used": 0}}, self.now))

        # Once rest ends (total 240 min elapsed since aw DONE): ada becomes free and can take work!
        ready = self.add("ready after rest", level="high")
        self.now += 200 * MIN
        self.set("dora", "busy", 0, wrote=self.now, quota=80.0)
        got3 = self.round()
        self.assertIn(("ACT", "ada", ready), [n[:3] for n in got3], got3)


if __name__ == "__main__":
    unittest.main()
