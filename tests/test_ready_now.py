"""Regression tests for first-round READY dispatch while keeping reminders delayed."""
import json

from test_idle_ctx import IdleCtxBase
from test_eng import eng
import loop


class ReadyNow(IdleCtxBase):
    def setUp(self):
        super().setUp()
        self.saved_mode = loop.value
        with eng.data() as db:
            loop.value(db, "mode", "live")

    def wakes(self):
        with eng.data() as db:
            return [(n["member"], n["task"]) for n in db.execute(
                "SELECT member, task FROM notice WHERE types='next' AND mark='ACT' ORDER BY id")]

    def test_new_idle_member_gets_ready_work_on_first_round_no_double_dispatch(self):
        task = self.add()
        self.set("ada", ago=0, session="fresh")
        self.round()
        self.assertEqual(self.wakes(), [("ada", task)])
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])

        # Subsequent round before pickup must not double-dispatch.
        self.round(15)
        self.assertEqual(self.wakes(), [("ada", task)])
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])
        self.gets("ada", task)

    def test_a_reserved_task_is_not_delivered_before_its_time(self):
        task = self.add(only=["ada", "ben"])
        due = int(self.now) + 90
        with eng.data() as db:
            eng.put(db, task, not_before=due)
        self.set("ada", ago=600, session="s-ada")
        self.round()
        with eng.data() as db:
            self.assertEqual(loop.value(db, "reservations")[str(task)]["member"], "ada")
        self.set("ada", ago=600, session="s-ada")
        self.set("ben", ago=600, session="s-ben")
        self.round(due - self.now - 0.001)
        self.assertEqual((self.wakes(), self.typed_to("ada"), self.typed_to("ben")), ([], [], []))
        for who in ("ada", "ben"):
            with self.assertRaisesRegex(eng.No, "not before"):
                eng.next_task(who, task)
        self.round(due - self.now)
        self.assertEqual(self.wakes(), [("ada", task)])
        self.assertEqual((self.typed_to("ada"), self.typed_to("ben")), ([loop.line("next", "ada")], []))
        self.assertIn("reserved for", eng.next_task("ben"))
        self.gets("ada", task)

    def test_multi_member_and_new_member_addition_dispatch_on_first_round(self):
        first = self.add(priority=1)
        second = self.add(priority=2)
        self.set("ada", ago=0, session="s-ada")
        self.set("ben", ago=0, session="s-ben")
        self.round()
        wakes = self.wakes()
        self.assertEqual(len(wakes), 2)
        self.assertCountEqual([t for _, t in wakes], [first, second])
        for who, tid in wakes:
            self.gets(who, tid)

        # Add a new member to the team and a new READY task; first idle round dispatches immediately.
        cfg = eng.team()
        cfg["members"]["eve"] = dict(name="eve", group="blue", levels=["low"], pane="%5")
        eng.config("lead", json.dumps(cfg))
        third = self.add(only=["eve"])
        self.set("eve", ago=0, session="s-eve")
        self.round(15)
        self.assertIn(("eve", third), self.wakes())
        self.gets("eve", third)

    def test_after_rename_member_receives_ready_work_without_remind_delay(self):
        task = self.add(only=["ada"])
        with eng.data() as db:
            loop.value(db, "shuffled", self.now)
        self.set("ada", ago=0, session="s-ada", name="old-ada")
        self.round()
        self.assertEqual(self.typed_to("ada"), ["/rename ada"])

        # Once renamed, ada is still well under REMIND=120 and receives next immediately.
        self.set("ada", ago=5, session="s-ada", name="ada")
        self.round(5)
        self.assertEqual(self.typed_to("ada"), ["/rename ada", loop.line("next", "ada")])
        self.assertEqual(self.wakes(), [("ada", task)])
        self.gets("ada", task)

    def test_running_task_reminders_and_shell_still_wait(self):
        running_task = self.add(only=["ada"])
        self.gets("ada", running_task)
        self.set("ada", ago=0, session="s-ada")
        self.round()
        self.round(loop.REMIND - 10)
        self.assertEqual(self.typed_to("ada"), [])
        self.round(15)
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])

        # Leftover shell still waits for TELL (300s) before READY dispatch.
        ready_task = self.add(only=["ben"])
        self.set("ben", state="shell", ago=0)
        self.round()
        self.round(loop.REMIND + 10)
        self.assertEqual(self.typed_to("ben"), [])
        self.round(loop.TELL)
        self.assertEqual(self.typed_to("ben"), [loop.line("next", "ben")])
        self.assertIn(("ben", ready_task), self.wakes())

    def test_protections_block_first_round_ready_dispatch(self):
        self.add()
        for kwargs in (
            dict(state="busy", ago=0),
            dict(state="idle", ago=0, draft="half typed"),
            dict(state="idle", ago=0, dialog="Confirm?"),
            dict(state="idle", ago=0, quota=0),
        ):
            self.set("ada", **kwargs)
            self.round(5)
            self.assertEqual(self.wakes(), [])
