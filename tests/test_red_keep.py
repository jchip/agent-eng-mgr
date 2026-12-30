"""992 (finding 19): RED --keep keeps the task and its machines while notifying the lead at once."""
import json, os, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng
from test_loop import Loop
import dash, loop


class RedKeep(Case):
    def test_lead_answers_via_cli_and_member_gets_the_message_once(self):
        a = self.add(machines=["bench"], minutes=30, only=["ada"])
        self.gets("ada", a)
        eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)

        def cli(*args):
            result = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"),
                                     *args, "--dir", self.team], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        def leases_and_starts():
            with eng.data() as db:
                return (list(db.execute("SELECT * FROM machine_use")),
                        eng.col(db, "SELECT act FROM log WHERE task = ? AND act IN ('started', 'answer started')", a))

        self.assertIn("part 1 failed", cli("notices", "--from", "lead"))
        item, = json.loads(cli("notices", "--from", "lead", "--json"))
        self.assertEqual((item["mark"], item["task"]), ("STILL OPEN", a))
        self.assertEqual([t["id"] for t in dash.snapshot()["lead"]], [a])
        before = self.task(a), leases_and_starts()
        line = "continue with part 2"
        self.no("only lead can answer", eng.answer, "ben", a, line)
        self.assertIn("keeps running", cli("answer", str(a), line, "--file", self.file, "--from", "lead"))

        self.assertEqual((self.task(a), leases_and_starts()), before)
        self.assertEqual(dash.snapshot()["lead"], [])
        self.assertEqual(cli("notices", "--from", "lead", "--json").strip(), "[]")
        self.no("nobody waits", eng.answer, "lead", a, "another answer")
        self.assertNotIn(line, cli("next", "--from", "ben"))
        out = cli("next", "--from", "ada")
        self.assertIn(f"YOUR TASK\nTask {a} ", out)
        self.assertIn(f"Lead's answer to task {a}: {line} ({self.file})", out)
        self.assertNotIn(line, cli("next", "--from", "ada"))
        self.assertIn(line, eng.show(a))

        eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)
        self.assertEqual([t["id"] for t in dash.snapshot()["lead"]], [a])
        eng.answer("lead", a, "retry that part")
        self.assertIn("retry that part", eng.next_task("ada"))
        self.assertEqual(dash.snapshot()["lead"], [])

    def test_only_the_latest_report_can_wait_for_an_answer_while_running(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        self.no("nobody waits", eng.answer, "lead", a, "continue")
        eng.report("ada", a, "RED", "first check failed", self.file, keep=True)
        eng.report("ada", a, "GREEN", "check passed", self.file)
        self.no("nobody waits", eng.answer, "lead", a, "continue")
        eng.report("ada", a, "RED", "second check failed", self.file, keep=True)
        self.edit(a, hold="pause")
        self.no("nobody waits", eng.answer, "lead", a, "continue")

    def test_red_keep_from_a_previous_run_cannot_be_answered(self):
        a = self.add(only=["ada"])
        with mock.patch("time.time", return_value=time.time()):
            self.gets("ada", a)
            eng.report("ada", a, "RED", "check failed", self.file, keep=True)
            self.edit(a, hold="pause")
            self.edit(a, state="READY")
            self.gets("ada", a)
            self.no("nobody waits", eng.answer, "lead", a, "continue")
            self.assertEqual(dash.snapshot()["lead"], [])
            eng.report("ada", a, "RED", "check failed", self.file, keep=True)
            eng.answer("lead", a, "retry this check")
            self.assertIn("retry this check", eng.next_task("ada"))

    def test_red_keep_keeps_task_and_machines_until_done_or_free(self):
        self.assertEqual(eng.VERSION, 7)
        a = self.add("multi-part run", machines=["bench"], minutes=30, only=["ada"])
        b = self.add("needs bench", machines=["bench"], only=["ben"])
        c = self.add("next for ada", only=["ada"])
        self.gets("ada", a)
        due_before = self.task(a)["due"]
        self.assertEqual(self.used(), {"bench": a})

        out = eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)
        self.assertIn(f"stored: task {a} RED (going on)", out)
        self.assertIn("keeps running with bench", out)
        self.assertNotIn("YOUR TASK", out)
        self.assertEqual(self.task(a)["state"], "RUNNING")
        self.assertEqual(self.task(a)["member"], "ada")
        self.assertEqual(self.task(a)["due"], due_before)
        self.assertEqual(self.used(), {"bench": a})

        # Nobody else gets the machine meanwhile.
        self.refused("ben", b, f"bench belongs to task {a}")
        self.no("belongs to task", eng.free, "ben", "bench")

        # ada still has task a in next, status, take, and until.
        nxt = eng.next_task("ada")
        self.assertIn(f"YOUR TASK\nTask {a} ", nxt)
        self.assertNotIn("waiting for the lead's answer", nxt)
        self.assertEqual(self.task(c)["state"], "READY")
        st = eng.status()
        self.assertEqual(st["members"]["ada"], [a])
        self.assertEqual(st["machines"]["bench"]["task"], a)
        eng.take("ada", "vm-1", a, "23:45")
        self.assertEqual(self.used(), {"bench": a, "vm-1": a})
        eng.until("ada", a, os.path.join(self.dir, "run.log"), ["DONE"], "23:45")

        # Explicit eng free releases vm-1 while bench stays held until DONE.
        eng.free("ada", "vm-1")
        self.assertEqual(self.used(), {"bench": a})
        self.refused("ben", b, f"bench belongs to task {a}")

        # Reporting DONE ends task a and frees bench so ben can take b.
        self.done("ada", a, "DONE", "parts 2 and 3 passed")
        self.assertEqual(self.task(a)["state"], "DONE")
        self.assertEqual(self.used(), {})
        self.gets("ben", b)
        self.assertEqual(self.used(), {"bench": b})

    def test_red_keep_then_free_machine_and_free_task(self):
        a = self.add(machines=["bench"], only=["ada"])
        b = self.add(machines=["bench"], only=["ben"])
        self.gets("ada", a)
        eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)
        self.no("still holds bench", eng.free_task, "ada", a, "cannot continue")
        eng.free("ada", "bench")
        self.assertEqual(self.used(), {})
        self.gets("ben", b)
        eng.free_task("ada", a, "cannot continue")
        self.assertEqual(self.task(a)["state"], "READY")

    def test_plain_red_still_ends_job_as_today(self):
        a = self.add(machines=["bench"], minutes=30, only=["ada"])
        self.gets("ada", a)
        out = eng.report("ada", a, "RED", "job failed", self.file)
        self.assertIn(f"stored: task {a} RED", out)
        self.assertIn("bench stays yours", out)
        self.assertEqual(self.task(a)["state"], "RED")
        self.assertIsNone(self.task(a)["due"])
        self.assertIn(f"waiting for the lead's answer on task {a}", eng.next_task("ada"))
        self.assertEqual(self.used(), {"bench": a})
        eng.free("ada", "bench")
        self.assertEqual(self.used(), {})

    def test_red_keep_followed_by_plain_red_ends_job(self):
        a = self.add(machines=["bench"], only=["ada"])
        self.gets("ada", a)
        eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)
        self.assertEqual(self.task(a)["state"], "RUNNING")
        eng.report("ada", a, "RED", "part 2 also failed, stopping", self.file)
        self.assertEqual(self.task(a)["state"], "RED")
        self.assertIsNone(self.task(a)["due"])

    def test_keep_validation_and_held_task(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        for st in ("DONE", "GREEN", "QUESTION"):
            self.no("--keep is only for RED", eng.report, "ada", a, st, "x", self.file, keep=True)
        self.no("needs --file", eng.report, "ada", a, "RED", "x", "", keep=True)

        # Held task stays stopped even with --keep.
        self.edit(a, hold="stop now")
        out = eng.report("ada", a, "RED", "found fault", self.file, keep=True)
        self.assertIn("STOPPED: task", out)
        self.assertEqual((self.task(a)["state"], self.task(a)["hold"]), ("WAITS", "stop now"))
        self.edit(a, state="READY"); self.gets("ada", a)

        # Non-RUNNING task (WAITS from QUESTION) refuses --keep.
        eng.report("ada", a, "QUESTION", "which way?")
        self.no("not RUNNING", eng.report, "ada", a, "RED", "bad", self.file, keep=True)
        eng.answer("lead", a, "way A")
        self.done("ada", a)

        # Already ended tasks (DONE and DROPPED) refuse --keep.
        self.no("not RUNNING", eng.report, "ada", a, "RED", "after done", self.file, keep=True)
        d = self.add(only=["ada"]); self.gets("ada", d); self.edit(d, state="DROPPED")
        self.no("not RUNNING", eng.report, "ada", d, "RED", "after drop", self.file, keep=True)

        # Look task refuses --keep.
        w = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", w); self.done("ada", w)
        look = w + 1
        self.gets("ben", look)
        self.no("not for a look", eng.report, "ben", look, "RED", "bad", self.file, keep=True)

    def test_eng_next_names_keep_flag_and_cli_works(self):
        a = self.add("work job", machines=["bench"], only=["ada"], needs_look=True, look_by=["ben"])
        nxt = eng.next_task("ada")
        self.assertIn("--keep", nxt)
        self.assertRegex(nxt, rf"RED.*--keep")

        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"),
             "report", str(a), "RED", "part 1 failed", "--file", self.file, "--keep", "--from", "ada"],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("RED (going on)", r.stdout)
        self.assertEqual(self.task(a)["state"], "RUNNING")
        self.assertEqual(self.used(), {"bench": a})
        self.done("ada", a)

        # Look task does not advertise --keep.
        look = a + 1
        look_nxt = eng.next_task("ben")
        self.assertNotIn("--keep", look_nxt)

        help_out = subprocess.run(
            [sys.executable, os.path.join(ROOT, "eng", "eng.py"), "--help"],
            capture_output=True, text=True, timeout=30).stdout
        self.assertIn("--keep", help_out)


class RedKeepLoop(Loop):
    def test_lead_hears_of_red_keep_at_once_even_on_p2_and_during_lead_quiet(self):
        a = self.add(priority=2, machines=["bench"], only=["ada"])
        self.gets("ada", a)
        self.set("ada", "busy", 60, wrote=self.now)
        # Immediately after add (within LEAD_QUIET), P2 RED --keep still notifies at once.
        eng.report("ada", a, "RED", "suite 1 failed", self.file, keep=True)
        got = self.round()
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][0], "NOW")
        self.assertIn("decide:", got[0][3])
        self.assertIn("RED (going on): suite 1 failed", got[0][3])
        self.assertIn(self.file, got[0][3])

        # Task stays RUNNING, so machine with no end time triggers no bogus "still holds" alert.
        self.assertEqual(self.round(300), [])
        self.assertEqual(eng.status()["plain"]["ada"], f"works on task {a}")

        # A second RED --keep with a different line also notifies at once.
        eng.report("ada", a, "RED", "suite 2 failed", self.file, keep=True)
        got2 = self.round(60)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("suite 2 failed", got2[0][3])

        # A plain RED with the same line as RED --keep is not deduplicated away.
        eng.report("ada", a, "RED", "suite 2 failed", self.file)
        self.assertEqual(self.task(a)["state"], "RED")
        self.round(60)
        got3 = self.round(loop.LATER)
        self.assertTrue(any("RED: suite 2 failed" in n[3] for n in got3), got3)

    def test_stats_counts_red_keep_as_worked_not_waited(self):
        a = self.add(only=["ada"])
        self.gets("ada", a)
        self.now += 15 * 60
        eng.report("ada", a, "RED", "part 1 failed", self.file, keep=True)
        self.now += 15 * 60
        self.done("ada", a, "DONE", "finished")
        out = eng.stats(1)
        self.assertRegex(out, r"(?m)^ada\s+30 min\s+0 min\s+0 min\s+1\s")


if __name__ == "__main__":
    unittest.main()
