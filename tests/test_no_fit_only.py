"""Name the first task reserved for other members in free-member status."""
import json
import os
import time
from pathlib import Path

from test_eng import Case, eng
import loop


class NoFitOnly(Case):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"] = {f"m{i}": m for i, m in enumerate(cfg["members"].values(), 1)}
        self.team = str(Path(self.dir, "member-ids"))
        os.environ["ENG_DIR"] = self.team
        eng.init()
        eng.config(None, json.dumps(cfg))

    def plain(self):
        return eng.status()["plain"]["m4"]

    def test_dependency_diagnostic_and_member_wait_remain_distinct(self):
        first = self.add("First prerequisite", only=["ada"])
        second = self.add("Second prerequisite", only=["ben"])
        self.gets("m1", first)
        self.gets("m2", second)
        task = self.add("Following work", after=[first, second], only=["dora"])
        self.assertIn(f"no task fits: depends on tasks {first}, {second}", self.plain())

        self.done("m1", first)
        self.done("m2", second)
        self.gets("m4", task)
        eng.report("m4", task, "QUESTION", "Proceed?")
        self.assertIn(f"waits for the lead's answer on task {task}", self.plain())
        now = time.time()
        states = {"m4": {"state": "idle", "since": now - 1000, "used": 0}}
        with eng.data() as db:
            free, _ = loop.free_members_info(db, eng.team(), states, now)
        self.assertEqual([entry["why"] for entry in free], [f"waits for task {task}"])

    def test_first_only_task_names_the_matching_members(self):
        self.add("Only an exclusion", never=["dora"])
        no = self.add("Sample\ncheck", only=["red"], never=["ada"], level="medium")
        later = self.add("Later task", only=["cleo"], priority=1)
        text = self.plain()
        self.assertIn(f"no task fits: --only task {no} (Sample check) waits for ben", text)
        self.assertNotIn(f"task {later}", text)
        self.assertNotIn("waits for ada", text)
        self.assertNotIn("waits for cleo", text)
        self.assertEqual(len(text.splitlines()), 1)

    def test_ready_task_returning_to_its_member_shows_today_name(self):
        no = self.add("Resume sample")
        self.gets("m1", no)
        self.done("m1", no, "QUESTION")
        other = self.add("New work", only=["ada"])
        self.gets("m1", other)
        eng.answer("lead", no, "Continue")
        text = self.plain()
        self.assertIn(f"no task fits: --only task {no} (Resume sample) waits for ada", text)
        self.assertNotIn("waits for m1", text)

    def test_machine_and_exclusion_do_not_claim_a_reserved_member(self):
        holder = self.add("Use the bench", machines=["bench"])
        self.gets("m1", holder)
        self.add("Bench is busy", machines=["bench"], only=["ada"])
        self.add("Only an exclusion", never=["dora"])
        self.assertIn("no task fits: 2 READY don't fit", self.plain())
        first = self.add("Reserved work", only=["ben", "cleo"])
        self.assertIn(f"--only task {first} (Reserved work) waits for ben, cleo", self.plain())

    def test_only_with_no_matching_member_says_so(self):
        no = self.add("Sample high task", only=["red"], never=["ada"], level="high")
        self.assertIn(f"--only task {no} (Sample high task) has no eligible member", self.plain())

    def test_first_reserved_diagnostic_skips_exclusion_and_level_mismatch(self):
        cfg = eng.team()
        cfg["members"]["m4"]["levels"] = ["low"]
        eng.config("lead", json.dumps(cfg))
        excluded = self.add("excluded", only=["ada"], never=["dora"], level="low")
        group = self.add("excluded group", only=["ada"], never=["blue"], level="low")
        high = self.add("wrong level", only=["ada"], level="high")
        good = self.add("eligible", only=["ada"], level="low")
        text = self.plain()
        self.assertIn(f"--only task {good} (eligible) waits for ada", text)
        for no in (excluded, group, high):
            self.assertNotIn(f"task {no} ", text)
        now = time.time()
        with eng.data() as db:
            free, skipped = loop.free_members_info(db, eng.team(), {"m4": {"state": "idle", "since": now - 1000, "used": 0}}, now)
        self.assertFalse(skipped)
        self.assertEqual(len(free), 1)
        self.assertIn(f"--only task {good} (eligible) waits for ada", free[0]["why"])

    def test_only_excluded_reserved_task_is_not_named(self):
        for excluded in ("dora", "blue"):
            no = self.add("excluded", only=["ada"], never=[excluded], level="low")
            self.assertNotIn(f"task {no}", self.plain())

    def test_reserved_diagnostic_excludes_review_conflicts(self):
        work = self.add("own work", level="low", only=["dora"], needs_look=True, look_by=["ada"])
        self.gets("m4", work)
        self.done("m4", work)
        forward = work + 1
        other = self.add("other work", level="low", only=["ada"], needs_look=True, look_by=["dora"])
        self.assertIn(f"YOUR TASK\nTask {other} ", eng.next_task("m1", other))
        self.done("m1", other)
        review = other + 1
        self.gets("m4", review)
        self.done("m4", review, "NOGO")
        self.edit(other, state="READY", only=["ada"])
        good = self.add("eligible", only=["ada"], level="low")
        text = self.plain()
        self.assertIn(f"--only task {good} (eligible) waits for ada", text)
        self.assertNotIn(f"task {forward} ", text)
        self.assertNotIn(f"task {other} ", text)

    def test_reserved_members_exclude_review_conflicts(self):
        work = self.add("work", level="low", only=["ben"], needs_look=True, look_by=["red"])
        self.gets("m2", work)
        self.done("m2", work)
        text = self.plain()
        self.assertIn(f"--only task {work + 1}", text)
        self.assertIn("waits for ada, cleo", text)
        self.assertNotIn("ben", text)

    def test_reserved_members_exclude_level_mismatch_even_for_direct_only(self):
        no = self.add("high work", only=["ben"], level="high")
        text = self.plain()
        self.assertIn(f"--only task {no} (high work) has no eligible member", text)
        self.assertNotIn("waits for ben", text)

    def test_reserved_members_exclude_out_members(self):
        eng.out("lead", "ben", "away")
        no = self.add("reserved", only=["red"], level="low")
        text = self.plain()
        self.assertIn(f"--only task {no} (reserved) waits for ada, cleo", text)
        self.assertNotIn("ben", text)

    def test_owned_task_does_not_name_ineligible_owner(self):
        no = self.add("resume", level="low")
        self.gets("m1", no)
        self.done("m1", no, "QUESTION")
        other = self.add("other", only=["ada"])
        self.gets("m1", other)
        eng.answer("lead", no, "continue")
        cfg = eng.team()
        cfg["members"]["m1"]["levels"] = ["high"]
        eng.config("lead", json.dumps(cfg))
        text = self.plain()
        self.assertIn(f"--only task {no} (resume) has no eligible member", text)
        self.assertNotIn("waits for ada", text)
