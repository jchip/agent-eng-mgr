"""The lead opens a reserved READY task to eligible teammates."""
from contextlib import redirect_stdout
import io
import json
import time
from unittest.mock import patch

from test_eng import Case, eng
import loop
from store import assignment


class OpenTask(Case):
    def open(self, no, who="lead"):
        out = io.StringIO()
        with redirect_stdout(out):
            eng.main(["open", str(no), "--from", who])
        return out.getvalue()

    def refuses(self, why, no, who="lead"):
        before = self.dump()
        with self.assertRaisesRegex(SystemExit, why):
            self.open(no, who)
        self.assertEqual(self.dump(), before)

    def dump(self):
        with eng.data() as db:
            return list(db.iterdump())

    def state(self, key, *new):
        with eng.data() as db:
            return loop.value(db, key, *new)

    def returned(self, **k):
        """A READY task that comes back to ada, who runs another one."""
        no = self.add(**k)
        self.gets("ada", no)
        eng.report("ada", no, "QUESTION", "which?")
        other = self.add("other", only=["ada"])
        self.gets("ada", other)
        eng.answer("lead", no, "second")
        self.assertEqual(self.task(no)["member"], "ada")
        return no, other

    def test_opens_a_return_and_keeps_history_and_active_work(self):
        no, other = self.returned()
        kept = self.add("kept", only=["ben"])
        self.state("ready_assignments", {"ada": dict(task=no, at=1.0, wait=None), "ben": dict(task=kept, at=1.0, wait=None)})
        before = self.task(other), self.task(kept)
        self.refused("cleo", no, "belongs to")
        self.assertIn(f"task {no} is open", self.open(no))
        self.assertIsNone(self.task(no)["member"])
        self.assertEqual(list(self.state("ready_assignments")), ["ben"])
        with eng.data() as db:
            self.assertFalse(assignment.returning(db, no, "ada"))
            log = db.execute("SELECT who, act FROM log WHERE task = ? ORDER BY id DESC", (no,)).fetchone()
        self.assertEqual(tuple(log), ("lead", "opened: no longer reserved for ada"))
        self.assertEqual((self.task(other), self.task(kept)), before)
        self.assertIn(f"task {no} is open to other members", eng.next_task("ada"))
        out = eng.next_task("cleo")
        self.assertIn(f"YOUR TASK\nTask {no} ", out)
        self.assertIn("Answer: second", out)

    def test_only_the_lead_and_only_a_reserved_ready_task(self):
        no, other = self.returned()
        self.refuses("lead", no, "ada")
        self.refuses("RUNNING", other)
        self.refuses("not reserved", self.add())
        self.refuses("no task 99", 99)
        self.edit(no, hold="later")
        self.refuses("WAITS", no)

    def test_refuses_while_machines_are_held(self):
        no, _ = self.returned(machines=["bench"])
        self.refuses("still holds bench: aem free bench --from lead", no)
        eng.free("lead", "bench")
        self.open(no)
        self.gets("ben", no)
        self.assertEqual(self.used(), {"bench": no})

    def test_the_tasks_own_rules_stay(self):
        cfg = eng.team()
        for who, rank in dict(ada="staff", ben="senior", cleo="staff", dora="staff").items():
            cfg["members"][who]["seniority"] = rank
        eng.config("lead", json.dumps(cfg))
        no, _ = self.returned(only=["ada", "ben", "dora"], never=["dora"], seniority="staff")
        self.open(no)
        self.refused("ben", no, "seniority staff")
        self.refused("cleo", no, "somebody else")
        self.refused("dora", no, "somebody else")

    def test_review_stays_independent_both_ways(self):
        no = self.add(look_by=["ben", "ada"])
        self.gets("ada", no)
        self.done("ada", no)
        look = no + 1
        self.gets("ben", look)
        self.done("ben", look, "NOGO")
        self.open(no)
        self.refused("ben", no, "looked at it")
        self.gets("dora", no)
        self.done("dora", no)
        self.open(look)
        self.refused("ada", look, "your own work")
        self.refused("dora", look, "your own work")
        self.gets("ben", look)

    def test_a_timed_task_keeps_its_time_and_state_file_but_not_its_member(self):
        for wait in (lambda no: eng.later("ada", no, "23:59", self.file),
                     lambda no: eng.report("ada", no, "QUESTION", "WAIT 23:59 paused", self.file)):
            no = self.add()
            self.gets("ada", no)
            wait(no)
            at = self.task(no)["not_before"]
            with eng.data() as db:
                other = {"99": dict(member="ben", not_before=at, at=1.0, warned_late=False)}
                loop.value(db, "reservations", {str(no): dict(member="ada", not_before=at, at=1.0, warned_late=False), **other})
            self.open(no)
            self.assertEqual(self.state("reservations"), other)
            self.state("reservations", {})
            self.assertEqual(self.task(no)["not_before"], at)
            self.assertIsNone(self.state("deferred")[str(no)]["prefer"])
            self.refused("ben", no, "not before")
            with patch("time.time", return_value=at + 1):
                self.assertIn(f"Continue from state file: {self.file}", eng.next_task("ben"))
                self.assertEqual(self.task(no)["member"], "ben")
                self.done("ben", no)

    def test_the_next_timed_choice_does_not_favour_the_old_member(self):
        no = self.add()
        self.gets("dora", no)
        eng.later("dora", no, "23:59", self.file)
        now = self.task(no)["not_before"] - 60
        states = {w: dict(state="idle", since=now - 1000, used=0) for w in eng.team()["members"]}
        self.state("mode", "live")
        for expected in ("dora", "ada"):
            with eng.data() as db, patch("time.time", return_value=now):
                loop.prepare_timed(db, eng.team(), states, now, lambda *a: None)
            self.assertEqual(self.state("reservations")[str(no)]["member"], expected)
            if expected == "dora":
                self.open(no)

    def test_a_failure_changes_nothing(self):
        no, _ = self.returned()
        before = self.dump()
        with patch("engine.ready_assignment.release", side_effect=eng.No("broken")), self.assertRaises(SystemExit):
            self.open(no)
        self.assertEqual(self.dump(), before)
