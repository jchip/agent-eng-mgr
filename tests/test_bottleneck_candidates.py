"""Bottleneck advice uses the task's real restrictions and availability."""
import json
import time

from test_eng import Case, eng
import loop


class BottleneckCandidates(Case):
    def advice(self, task, **members):
        states = {w: {"state": s} if isinstance(s, str) else s for w, s in members.items()}
        now = time.time()
        lines = []

        def tell(mark, key, who, no, text):
            if no == task:
                lines.append(text.partition("What would free it: ")[2])

        with eng.data() as db:
            cfg = eng.team()
            loop.of_bottleneck(db, cfg, states, now, tell)
            loop.of_bottleneck(db, cfg, states, now + loop.BOTTLE, tell)
        line, = lines
        return line

    def test_only_names_qualified_members_with_free_members_first(self):
        cfg = eng.team()
        for who in ("zeta", "beta", "alpha", "excluded"):
            cfg["members"][who] = {"name": who, "group": "blue", "levels": ["low", "high"]}
        eng.config("lead", json.dumps(cfg))
        work = self.add("Reserved high task", only=["ada"], never=["excluded"], level="high")
        text = self.advice(work, ada="busy", ben="idle", cleo="idle", dora="busy", zeta="idle", alpha="idle",
                           beta={"state": "idle", "quota": 0}, excluded="idle")
        self.assertEqual(text, "another member: alpha, zeta, beta, dora")

    def test_does_not_name_members_while_a_machine_is_taken(self):
        holder = self.add("Hold the bench", machines=["bench"], only=["cleo"])
        self.gets("cleo", holder)
        work = self.add("Reserved high task", machines=["bench"], only=["ada"], level="high")
        self.assertEqual(self.advice(work, ada="busy", dora="idle"), f"a machine (bench belongs to task {holder})")

    def test_a_previous_reviewer_cannot_be_suggested_for_the_work(self):
        cfg = eng.team()
        cfg["members"]["ben"]["levels"].append("high")
        eng.config("lead", json.dumps(cfg))
        work = self.add("Sample work", only=["cleo"])
        review = self.add("Sample review", kind="look", look_at=[work], only=["ben"])
        self.gets("cleo", work)
        self.done("cleo", work)
        self.gets("ben", review)
        self.done("ben", review, "GO")
        self.edit(work, state="READY", only=["ada"], level="high")
        self.assertEqual(self.advice(work, ada="busy", ben="idle", dora="idle"), "another member: dora")

    def test_a_previous_worker_cannot_be_suggested_for_the_review(self):
        cfg = eng.team()
        cfg["members"]["ben"]["levels"].append("high")
        eng.config("lead", json.dumps(cfg))
        work = self.add("Sample work", only=["dora"])
        self.gets("dora", work)
        self.done("dora", work)
        review = self.add("Sample review", kind="look", look_at=[work], only=["ada"], level="high")
        self.assertEqual(self.advice(review, ada="busy", ben="idle", dora="idle"), "another member: ben")
