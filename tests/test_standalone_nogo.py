"""A standalone NO GO is finished review work with an outstanding lead decision."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
import dash
import loop
import shuffle
from lead_wake import LeadWake


class Standalone(Case):
    def review(self, **options):
        no = self.add("Review input", kind="look", only=["ada"], **options)
        self.gets("ada", no)
        self.done("ada", no, "NOGO", "missing check")
        return no

    def resolve(self, no, *args, who="lead"):
        text = io.StringIO()
        with redirect_stdout(text), redirect_stderr(text):
            eng.main(["resolve", str(no), "--from", who, *map(str, args)])
        return text.getvalue()

    def dashboard(self):
        snap = dash.snapshot()
        return dash.plain(dash.lead_part(snap, time.time())[4]), dash.plain(dash.tasks_part(snap, time.time(), 140)[4])

    def test_decision_survives_read_and_edit_until_lead_closes(self):
        no = self.review(machines=["bench"])
        self.assertEqual(self.used(), {})
        self.assertEqual(self.task(no)["state"], "NOGO")
        self.assertIn("resolve TASK", eng.parser().format_help())
        lead, tasks = self.dashboard()
        self.assertIn("NO GO", lead)
        self.assertIn("missing check", lead)
        self.assertNotIn("Review input", tasks)
        notices = LeadWake.read_notices("lead")
        for word in ("NO GO", "resolve", "--repair", "--close", self.file):
            self.assertIn(word, notices[0]["text"])
        LeadWake.mark_read(notices)
        self.edit(no, priority=1, title="Retitled")
        self.assertIn("read ", self.dashboard()[0])
        self.assertIn("resolve", LeadWake.read_notices("lead")[0]["text"])
        self.assertIn("NO GO needs the lead", eng.screen(eng.status()))
        self.assertIn("State: NOGO", eng.show(no))
        self.no("NO GO", self.done, "ada", no, "GO")
        self.no("nobody waits", eng.answer, "lead", no, "ignore")
        self.no("resolve", self.edit, no, state="DROPPED")
        for args in ((), ("--close", "  "), ("--close", "why", "--repair", 2)):
            with self.assertRaises(SystemExit):
                self.resolve(no, *args)
        with self.assertRaisesRegex(SystemExit, "only lead"):
            self.resolve(no, "--close", "why", who="ada")
        self.assertEqual(self.task(no)["state"], "NOGO")
        self.resolve(no, "--close", "covered elsewhere")
        self.assertEqual(self.task(no)["state"], "DONE")
        self.assertEqual(dash.snapshot()["lead"], [])
        self.assertIn("NO GO closed: covered elsewhere", self.dashboard()[1])
        for word in ("State: DONE", "NOGO: missing check", self.file, "lead: NO GO closed: covered elsewhere"):
            self.assertIn(word, eng.show(no))
        with self.assertRaises(SystemExit):
            self.resolve(no, "--close", "again")

    def test_link_restart_completion_and_dependencies(self):
        no = self.review()
        waiting = self.add("Blocked", after=[no], only=["cleo"])
        repair = self.add("Fix", only=["ben"])
        self.resolve(no, "--repair", repair)
        label = f"repair in task {repair}"
        lead, tasks = self.dashboard()
        self.assertNotIn("NO GO", lead)
        self.assertIn(label, tasks)
        self.assertNotIn("🚨", tasks)
        self.assertIn(label, eng.show(no))
        self.assertIn(label, eng.screen(eng.status()))
        command = [sys.executable, "-B", ROOT + "/eng/eng.py", "status", "--dir", self.team, "--json"]
        rows = json.loads(subprocess.check_output(command, timeout=10))["tasks"]
        row = next(t for t in rows if t["id"] == no)
        self.assertEqual((row["state"], row["repair"], row["why"]), ("NOGO", repair, label))
        self.gets("ben", repair)
        self.refused("cleo", waiting, f"depends on task {no}")
        self.done("ben", repair, "RED")
        self.assertEqual(self.task(no)["state"], "NOGO")
        self.assertEqual([t["id"] for t in dash.snapshot()["lead"]], [repair])
        eng.answer("lead", repair, "continue")
        self.done("ben", repair)
        self.assertEqual(self.task(no)["state"], "DONE")
        self.gets("cleo", waiting)
        for word in ("NOGO: missing check", "lead: NO GO: " + label, "eng: NO GO closed: " + label, self.file):
            self.assertIn(word, eng.show(no))
        self.assertIn(f"repairs NO GO from task {no}", eng.show(repair))
        self.assertIn("NO GO closed", self.dashboard()[1])

    def test_shared_repair_and_departing_reviewer(self):
        first, second = self.review(), self.review()
        repair = self.add(only=["ben"])
        with eng.data() as db:
            cfg = eng.team()
            notices = loop.of_reports(db, cfg)
            batch = dict(urgent=[], free=[], collected=notices)
            summary = loop.format_checkin(db, cfg, batch, time.time())
            self.assertIn("decide:", summary)
            self.assertEqual(batch["visible_decisions"], notices)
            shuffle.leaves(db, cfg, "ada", "ada", "ben", [])
        self.assertEqual(len(dash.snapshot()["lead"]), 2)
        for no in (first, second):
            self.resolve(no, "--repair", repair)
        self.gets("ben", repair)
        self.done("ben", repair)
        for no in (first, second):
            self.assertEqual(self.task(no)["state"], "DONE")
            self.assertIn("ada: NOGO", eng.show(no))

    def test_dropped_repair_needs_a_new_decision_and_done_repair_closes_immediately(self):
        no = self.review()
        first = self.add()
        second = self.add(only=["ben"])
        self.resolve(no, "--repair", first)
        self.edit(first, state="DROPPED")
        self.assertIn("NO GO", self.dashboard()[0])
        self.assertIn(f"repair task {first} dropped", eng.show(no))
        self.edit(first, state="READY")
        self.assertIsNone(self.task(no)["repair"])
        eng.next_task("ben", second)
        self.done("ben", second)
        self.resolve(no, "--repair", second)
        self.assertEqual(self.task(no)["state"], "DONE")
        self.assertIn(f"repair in task {second} done", eng.show(no))

    def test_invalid_links_and_later_cycles_roll_back(self):
        no = self.review()
        after = self.add(after=[no])
        indirect = self.add(after=[after])
        repair = self.add()
        dropped = self.add()
        self.edit(dropped, state="DROPPED")
        look = self.add(kind="look")
        for bad in (0, 999, no, dropped, look, after, indirect):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                self.resolve(no, "--repair", bad)
            self.assertIsNone(self.task(no)["repair"])
        with self.assertRaisesRegex(SystemExit, "only lead"):
            self.resolve(no, "--repair", repair, who="ben")
        self.resolve(no, "--repair", repair)
        self.no("own review", self.edit, repair, after=[indirect])
        self.no("look task", self.edit, repair, kind="look")
        self.no("look task", self.edit, repair, look_at=[after])
        self.no("resolve", self.edit, no, look_at=[repair])
        self.assertEqual(self.task(no)["repair"], repair)
        self.assertNotIn("After:", eng.show(repair))

    def test_crossed_repair_links_cannot_create_a_cycle(self):
        first, second = self.review(), self.review()
        left, right = self.add(after=[second]), self.add(after=[first])
        self.resolve(first, "--repair", left)
        with self.assertRaisesRegex(SystemExit, "own review"):
            self.resolve(second, "--repair", right)
        self.assertIsNone(self.task(second)["repair"])

    def test_an_automatic_sendback_keeps_the_old_verdict_only_in_history(self):
        no = self.review()
        self.resolve(no, "--close", "reviewed")
        other = self.add(kind="look", look_at=[no], only=["ben"])
        self.gets("ben", other)
        self.done("ben", other, "NOGO")
        self.gets("ada", no)
        self.done("ada", no, "GO", "now correct")
        self.assertNotIn("verdict", self.task(no))
        self.assertIn("NO GO closed: reviewed", eng.show(no))
        self.assertIn("GO: now correct", eng.show(no))

    def test_legacy_dashboard_and_reopen_leave_other_outcomes_alone(self):
        no = self.review()
        work = self.add(only=["ben"], needs_look=True, look_by=["ada"])
        self.gets("ben", work)
        self.done("ben", work)
        linked = work + 1
        self.gets("ada", linked)
        self.done("ada", linked, "NOGO")
        red = self.add(only=["cleo"])
        self.gets("cleo", red)
        self.done("cleo", red, "RED")
        with eng.data() as db:
            db.execute("DROP TABLE task_nogo")
        self.assertEqual({t["id"] for t in dash.snapshot()["lead"]}, {no, red})
        self.assertEqual(self.task(no)["state"], "NOGO")
        self.assertEqual(self.task(work)["state"], "READY")
        for other in (linked, red):
            self.assertEqual(self.task(other)["state"], "RED")
            with self.assertRaises(SystemExit):
                self.resolve(other, "--close", "ignored")
        self.edit(no, state="READY")
        self.gets("ada", no)
        self.done("ada", no, "GO")
        self.assertEqual(self.task(no)["state"], "DONE")
        self.assertNotIn("verdict", self.task(no))
        self.assertNotIn("NO GO closed", self.dashboard()[1])
