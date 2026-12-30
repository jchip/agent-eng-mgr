"""Name the first task reserved for other members in free-member status."""
import json
import os
from pathlib import Path

from test_eng import Case, eng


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
