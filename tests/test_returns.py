"""Automatic returns in temporary teams with simulated panes."""
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
import loop


class Returns(FakeLive):
    def question(self, **opts):
        task = self.add(**opts)
        self.gets("ada", task)
        eng.report("ada", task, "QUESTION", "which?")
        return task

    def reason(self, task):
        return next(t["why"] for t in eng.status()["tasks"] if t["id"] == task)

    def test_answer_dispatch_survives_owner_flicker(self):
        task = self.question()
        other = self.add(only=["ada"])
        self.gets("ada", other)
        eng.answer("lead", task, "second")
        self.set("ben", ago=loop.REMIND)
        for state in ("idle", "busy", "idle"):
            self.set("ada", state)
            self.round(1)
            self.assertIn("open to another member", self.reason(task))
            self.assertEqual(self.typed_to("ben"), [loop.line("next", "ben")])
        self.assertIn("Answer: second", eng.next_task("ben"))
        self.assertEqual(self.task(task)["member"], "ben")
        self.assertEqual(self.task(other)["member"], "ada")

    def test_return_requires_a_free_eligible_peer_and_no_lease(self):
        task = self.question(machines=["bench"], only=["ada"])
        self.gets("ada", self.add(only=["ada"]))
        self.set("ben")
        self.round()
        eng.answer("lead", task, "second")
        self.edit(task, only=[])
        self.refused("ben", task, "belongs")
        self.assertEqual(self.used(), {"bench": task})
        eng.free("ada", "bench")
        self.edit(task, only=["ada"])
        self.refused("ben", task, "somebody else")
        self.assertNotIn("open to another member", self.reason(task))
        self.edit(task, only=[])
        self.now += loop.DEAD + 1
        self.refused("ben", task, "belongs")
        self.set("ben", "busy")
        self.round()
        self.refused("ben", task, "belongs")
        self.set("ben")
        self.round()
        self.gets("ben", task)

    def test_conflicting_side_task(self):
        task = self.question(side=True)
        self.gets("ada", self.add(side=True, only=["ada"]))
        self.set("ada")
        self.set("ben")
        self.round()
        eng.answer("lead", task, "second")
        self.gets("ben", task)

    def test_side_task_leaves_main_slot_free(self):
        task = self.question()
        self.gets("ada", self.add(side=True, only=["ada"]))
        self.set("ada")
        self.set("ben")
        self.round()
        eng.answer("lead", task, "second")
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.gets("ada", task)

    def test_repair_and_repeat_review_keep_separation(self):
        task = self.add(needs_look=True, never=["dora"])
        self.gets("ada", task)
        self.done("ada", task)
        look = task + 1
        self.gets("ben", look)
        self.gets("ada", self.add(only=["ada"]))
        for who in eng.team()["members"]:
            self.set(who)
        self.round()
        self.done("ben", look, "NOGO")
        self.refused("ben", task, "looked at it")
        self.refused("dora", task, "somebody else")
        self.gets("cleo", task)
        self.gets("ben", self.add(only=["ben"]))
        self.done("cleo", task)
        self.refused("cleo", look, "your own work")
        self.gets("dora", look)

    def test_answer_respects_existing_handout(self):
        task = self.question()
        other = self.add(only=["ada"])
        self.set("ada", ago=loop.REMIND)
        self.set("ben", ago=loop.REMIND)
        self.round()
        self.assertEqual(self.typed_to("ada"), [loop.line("next", "ada")])
        eng.answer("lead", task, "second")
        self.assertEqual(self.task(task)["state"], "READY")
        self.round(1)
        self.assertEqual(self.typed_to("ben"), [loop.line("next", "ben")])
        self.gets("ben", task)
        self.gets("ada", other)

    def test_invalid_handout_does_not_displace_owner(self):
        task = self.question()
        other = self.add(only=["ada"])
        self.set("ada", ago=loop.REMIND)
        self.set("ben")
        self.round()
        self.edit(other, only=["ben"])
        eng.answer("lead", task, "second")
        self.assertEqual(self.task(task)["state"], "RUNNING")
        self.gets("ada", task)

    def test_crossed_handouts_do_not_keep_each_other_open(self):
        side = self.question(side=True)
        other = self.add(side=True, only=["ada"], priority=3)
        self.gets("ada", other)
        main = self.add(priority=1)
        self.gets("ben", main)
        eng.report("ben", main, "QUESTION", "which?")
        self.set("ada", ago=loop.REMIND)
        self.set("ben", ago=loop.REMIND)
        eng.answer("lead", side, "second")
        self.round()
        eng.answer("lead", main, "first")
        self.round(1)
        with eng.data() as db:
            choices = loop.value(db, "ready_assignments")
        self.assertEqual({w: c["task"] for w, c in choices.items()}, {"ben": side, "ada": main})
        self.assertIn(f"YOUR TASK\nTask {side} ", self.done("ada", other))
        self.gets("ben", main)

    def handouts(self, owners, choices):
        with eng.data() as db:
            loop.value(db, "beat", self.now)
            loop.value(db, "states", {w: dict(state="idle") for w in choices})
            loop.value(db, "ready_assignments", {w: dict(task=t, at=self.now) for w, t in choices.items()})
            for owner, task in owners.items():
                eng.put(db, task, member=owner)
                eng.assignment.mark_return(db, task, owner)

    def test_idle_owners_with_crossed_returns_keep_their_tasks(self):
        a, b = self.add(), self.add()
        self.handouts({"ada": a, "ben": b}, {"ada": b, "ben": a})
        with eng.data() as db, patch.object(eng.queue, "ready", wraps=eng.queue.ready) as scans:
            self.assertFalse(eng.open_return(db, eng.team(), eng.get(db, a)))
            scans.assert_not_called()
        self.assertEqual([t["why"] for t in eng.status()["tasks"]], ["goes back to ada", "goes back to ben"])
        self.gets("ada", a)
        self.gets("ben", b)

    def test_return_chain_requires_a_valid_last_handout(self):
        a, b, other = self.add(), self.add(), self.add()
        self.handouts({"ada": a, "ben": b}, {"ada": b, "ben": other})
        self.assertIn("open to another member", self.reason(a))
        self.edit(other, only=["cleo"])
        self.assertEqual(self.reason(a), "goes back to ada")
        self.gets("ada", a)
        self.gets("ben", b)
