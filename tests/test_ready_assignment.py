import json
from pathlib import Path
import re
from unittest.mock import patch

from test_idle_ctx import IdleCtxBase
from test_eng import eng
import loop


class ReadyAssignment(IdleCtxBase):
    def configure(self, fifth=False):
        cfg = eng.team()
        if fifth:
            cfg["members"]["eve"] = dict(name="eve", group="blue", levels=["low"], pane="%5")
        else:
            cfg["members"]["ada"]["first"] = True
        eng.config("lead", json.dumps(cfg))
        return list(cfg["members"])

    def wakes(self):
        return [(who, int(task)) for who, task in re.findall(
            r'TYPED to (\w+) task (\d+): "Run: .*? next ', self.log())]

    def test_one_ready_keeps_one_warm_member_through_clear_and_wake(self):
        members = self.configure(fifth=True)
        for who in members:
            last = self.add(only=[who])
            self.gets(who, last)
            self.finish_fresh(who, last)
            self.set(who, ago=loop.REMIND + 5, used=120_000, cache_ends=self.now + 3600)
        task = self.add()

        self.round()
        self.round(15)
        self.assertEqual([self.typed_to(who) for who in members], [["/clear"], [], [], [], []])
        self.set("ada", ago=loop.REMIND, session="fresh")
        self.round(15)
        self.set("ada", ago=loop.REMIND, session="fresh")
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", task)])
        self.assertEqual([self.typed_to(who) for who in members],
                         [["/clear", loop.line("next", "ada")], [], [], [], []])
        self.gets("ada", task)

    def test_three_wakes_match_three_claims_in_reverse_order(self):
        members = self.configure()
        first = self.add(priority=1)
        second = self.add(priority=2)
        exclusive = self.add(priority=3, only=["ada"])
        for who in members:
            self.set(who, ago=loop.REMIND + 5)

        self.round()
        wakes = self.wakes()
        self.assertCountEqual([task for _, task in wakes], [first, second, exclusive])
        self.assertEqual(len({who for who, _ in wakes}), 3)
        self.assertIn(("ada", exclusive), wakes)
        self.round(15)
        self.assertEqual(self.wakes(), wakes)
        for who, task in reversed(wakes):
            self.gets(who, task)
        self.assertNotIn("YOUR TASK", eng.next_task(next(who for who in members if who not in dict(wakes))))

    def test_release_wake_when_task_eligibility_changes(self):
        for who in self.configure():
            self.set(who, ago=loop.REMIND + 5)
        task = self.add()
        self.round()
        self.assertEqual(self.wakes(), [("ada", task)])

        self.edit(task, only=["ben"])
        self.round(15)
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", task), ("ben", task)])
        self.gets("ben", task)

    def test_new_priority_does_not_replace_a_logged_assignment(self):
        self.set("ada", ago=loop.REMIND)
        original = self.add(priority=2)
        self.round()
        urgent = self.add(priority=1)
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", original)])
        self.gets("ada", original)
        self.assertIsNone(self.task(urgent)["member"])

    def test_takes_first_and_seniority_choose_the_member(self):
        cfg = eng.team()
        cfg["members"]["ada"].update(first=True, seniority="senior")
        cfg["members"]["dora"].update(takes_first=["high"], seniority="senior")
        eng.config("lead", json.dumps(cfg))
        self.set("ada", ago=loop.REMIND)
        self.set("dora", ago=loop.REMIND)
        first = self.add(level="high")
        self.round()
        self.assertEqual(self.wakes(), [("dora", first)])
        self.gets("dora", first)
        self.done("dora", first)

        cfg["members"]["ada"]["seniority"] = "staff"
        eng.config("lead", json.dumps(cfg))
        second = self.add(level="high")
        self.round(15)
        self.assertEqual(self.wakes(), [("dora", first), ("ada", second)])
        self.gets("ada", second)

    def test_a_stale_choice_cannot_clear_the_old_members_context(self):
        last = self.add(only=["ada"])
        self.gets("ada", last)
        self.finish_fresh("ada", last)
        self.set("ada", ago=loop.REMIND + 5, used=120_000, cache_ends=self.now + 3600)
        self.set("ben", ago=loop.REMIND + 5)
        task = self.add()
        judge = loop.judge

        def edit_after_choice(db, *args):
            notices = judge(db, *args)
            db.execute("INSERT INTO task_who VALUES (?, 'ben', 'only')", (task,))
            return notices

        with patch("loop.judge", edit_after_choice):
            self.round()
        self.assertEqual(self.typed_to("ada"), [])
        self.round(15)
        self.assertEqual(self.wakes(), [("ben", task)])

    def test_machine_conflict_waits_for_the_first_claim_to_finish(self):
        self.set("ada", ago=loop.REMIND)
        self.set("ben", ago=loop.REMIND)
        first = self.add(priority=1, machines=["bench"])
        second = self.add(priority=2, machines=["bench"], only=["ben"])
        self.round()
        self.assertEqual(self.wakes(), [("ada", first)])
        self.gets("ada", first)
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", first)])
        self.done("ada", first)
        self.round(15)
        self.assertEqual([task for _, task in self.wakes()], [first, second])

    def test_one_side_task_wakes_one_member_waiting_for_a_log(self):
        for who in ("ada", "ben"):
            task = self.add(only=[who])
            self.gets(who, task)
            eng.until(who, task, str(Path(self.dir, f"{who}.log")), ["DONE"], self.hhmm_at(1200))
            self.set(who, ago=180)
        side = self.add(side=True)
        self.round(180)
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", side)])
        self.assertIn(f"ALSO YOURS, A SIDE TASK\nTask {side} ", eng.next_task("ada"))

    def test_one_side_task_wakes_one_member_who_mostly_waits(self):
        for who in ("ada", "ben"):
            task = self.add(only=[who])
            self.gets(who, task)
            self.set(who, ago=60)
        with eng.data() as db:
            loop.value(db, "wait_hist", {who: [1] * loop.WAIT_ROUNDS for who in ("ada", "ben")})
        side = self.add(side=True)
        self.round()
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", side)])
        self.assertIn(f"ALSO YOURS, A SIDE TASK\nTask {side} ", eng.next_task("ada"))
