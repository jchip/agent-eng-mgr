"""A busy owner leaves a batch of returned work available to idle peers."""
import json

from test_ctx import FakeLive
from test_eng import eng
import loop


class ReturnBatch(FakeLive):
    peers = ("ben", "cleo", "dora", "eve")

    def returned_work(self):
        cfg = eng.team()
        cfg["members"]["eve"] = dict(name="eve", group="blue", levels=["low"], pane="%5")
        cfg["members"]["erin"] = dict(name="erin", group="blue", levels=["low"], pane="%6")
        eng.config("lead", json.dumps(cfg))

        answers = []
        for _ in range(2):
            task = self.add("Question")
            self.gets("ada", task)
            eng.report("ada", task, "QUESTION", "Which option?")
            answers.append(task)

        work = self.add("Work to review again", needs_look=True)
        self.gets("erin", work)
        self.done("erin", work)
        review = work + 1
        self.gets("ada", review)
        self.done("ada", review, "NOGO")

        repairs = []
        for _ in range(2):
            task = self.add("Work to repair", needs_look=True)
            self.gets("ada", task)
            self.done("ada", task)
            repairs.append(task)

        main = self.add("Unrelated main task", only=["ada"])
        self.gets("ada", main)
        for task in answers:
            eng.answer("lead", task, "Use the second option")
        self.gets("erin", work)
        report = self.done("erin", work)
        for task in repairs:
            self.assertIn(f"YOUR TASK\nTask {task + 1} ", report)
            report = self.done("erin", task + 1, "NOGO")

        batch = {*answers, *repairs, review}
        for task in batch:
            row = self.task(task)
            self.assertEqual((row["state"], row["member"]), ("READY", "ada"), task)
        return main, batch

    def handouts(self):
        with eng.data() as db:
            return [tuple(row) for row in db.execute(
                "SELECT member, task FROM notice WHERE types = 'next' AND typed IS NOT NULL ORDER BY id")]

    def assert_batch(self, handouts, batch):
        self.assertCountEqual([who for who, _ in handouts], self.peers)
        tasks = {task for _, task in handouts}
        self.assertEqual(len(tasks), len(self.peers), handouts)
        self.assertLessEqual(tasks, batch)

    def idle_peers(self):
        for who in self.peers:
            self.set(who, ago=loop.REMIND + 5)

    def test_four_immediate_handouts_survive_owner_turn_transitions(self):
        main, batch = self.returned_work()
        self.set("ada", "busy")
        self.round()
        self.idle_peers()
        self.round(1)
        handouts = self.handouts()
        self.assert_batch(handouts, batch)

        for state in ("idle", "busy", "idle", "busy"):
            self.set("ada", state)
            self.round(1)
        self.assertEqual(self.handouts(), handouts)
        for who, task in reversed(handouts):
            self.gets(who, task)
        self.assertEqual(self.task(main)["state"], "RUNNING")

    def test_owner_claim_leaves_four_distinct_peer_assignments(self):
        main, batch = self.returned_work()
        self.set("ada", "busy", ago=eng.RETURN_TIMEOUT + 2)
        self.round()
        self.idle_peers()
        self.round(1)
        self.assert_batch(self.handouts(), batch)

        self.set("ada", "idle")
        self.round(1)
        self.done("ada", main)
        before_claims = [self.task(task) for task in batch]
        running = [row for row in before_claims if row["state"] == "RUNNING"]
        self.assertEqual([row["member"] for row in running], ["ada"])
        remaining = batch - {running[0]["id"]}

        self.round(1)
        claims = {who: eng.next_task(who) for who in reversed(self.peers)}
        rows = [self.task(task) for task in remaining]
        self.assertCountEqual([(row["state"], row["member"]) for row in rows],
                              [("RUNNING", who) for who in self.peers],
                              {who: out for who, out in claims.items() if "NO TASK FITS" in out})
