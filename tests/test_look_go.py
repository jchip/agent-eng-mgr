"""969: a look answers GO or NOGO, and NO GO never passes for a GO."""
import os, re, subprocess, sys, unittest

from test_eng import ROOT, Case, eng
from test_loop import Loop
import loop


class LookGoNoGo(Case):
    def test_done_refused_on_look_in_one_sentence_naming_go_and_nogo(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        join = self.add(after=[a], only=["dora"])
        self.gets("ada", a); self.done("ada", a)
        look = join + 1
        self.gets("ben", look)

        with self.assertRaises(eng.No) as ctx:
            eng.report("ben", look, "DONE", "NO GO: blocker found", self.file)
        msg = str(ctx.exception)
        self.assertIn("GO", msg)
        self.assertIn("NOGO", msg)
        self.assertNotIn("\n", msg)
        self.assertNotIn(". ", msg.rstrip("."))

        # Nothing changed: look still RUNNING, work still DONE, waiting task still blocked, no report stored.
        self.assertEqual(self.task(look)["state"], "RUNNING")
        self.assertEqual(self.task(a)["state"], "DONE")
        self.refused("dora", join, f"depends on task {look}")
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT count(*) FROM report WHERE task = ?", look)[0], 0)

        # Also refused without --file, and on a standalone --kind look task.
        self.no("NOGO", eng.report, "ben", look, "DONE", "no go")
        standalone = self.add("check branch", kind="look", only=["cleo"])
        self.gets("cleo", standalone)
        self.no("NOGO", eng.report, "cleo", standalone, "DONE", "all good", self.file)

    def test_go_and_nogo_refused_on_non_look_tasks(self):
        for kind in ("code", "read", "design"):
            t = self.add(f"work {kind}", kind=kind, only=["ada"])
            self.gets("ada", t)
            for word in ("GO", "NOGO"):
                self.no("look", eng.report, "ada", t, word, "result", self.file)
                self.no("look", eng.report, "ada", t, word, "result")
            self.assertEqual(self.task(t)["state"], "RUNNING")
            with eng.data() as db:
                self.assertEqual(eng.col(db, "SELECT count(*) FROM report WHERE task = ?", t)[0], 0)
            self.done("ada", t)

    def test_go_and_nogo_need_file(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = a + 1
        self.gets("ben", look)
        self.no("needs --file", eng.report, "ben", look, "GO", "clean")
        self.no("needs --file", eng.report, "ben", look, "NOGO", "broken")

    def test_go_finishes_look_unblocks_waiting_and_gives_next_task(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"], level="medium")
        join_work = self.add(after=[a], only=["dora"])
        next_ben = self.add(only=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = next_ben + 1
        join_look = self.add(after=[look], only=["cleo"])

        self.gets("ben", look)
        self.refused("dora", join_work, f"depends on task {look}")
        self.refused("cleo", join_look, f"depends on task {look}")

        out = eng.report("ben", look, "GO", "looks clean", self.file)
        self.assertIn(f"stored: task {look} GO", out)
        self.assertIn(f"YOUR TASK\nTask {next_ben} ", out)
        self.assertEqual(self.task(look)["state"], "DONE")
        self.assertEqual(self.task(next_ben)["state"], "RUNNING")
        self.gets("dora", join_work)
        self.gets("cleo", join_look)
        self.assertRegex(eng.stats(1), r"(?m)^ben\s+\d+ min\s+\d+ min\s+\d+ min\s+1\s")

    def test_nogo_returns_work_keeps_waiters_closed_reopens_look_and_frees_reviewer(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"], level="medium")
        join_work = self.add(after=[a], only=["dora"])
        next_ben = self.add(only=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = next_ben + 1
        join_look = self.add(after=[look], only=["cleo"])

        self.gets("ben", look)
        out = eng.report("ben", look, "NOGO", "blocker in parser", self.file)
        self.assertIn(f"stored: task {look} NOGO", out)
        self.assertIn(f"Task {a} goes back to ada", out)
        self.assertIn(f"YOUR TASK\nTask {next_ben} ", out)
        self.assertNotIn("waiting for the lead's answer", out)
        self.assertEqual(self.task(look)["state"], "RED")
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("READY", "ada"))
        self.assertIn("NO GO", self.task(a)["note"])
        self.assertIn("blocker in parser", self.task(a)["note"])
        self.assertIn(self.file, self.task(a)["note"])
        self.refused("dora", join_work, f"depends on task {a}")
        self.refused("cleo", join_look, f"depends on task {look}")

        # Builder gets work back with the file, fixes it, and reports DONE -> look reopens for ben.
        back = eng.next_task("ada")
        self.assertIn(f"YOUR TASK\nTask {a} ", back)
        self.assertIn("blocker in parser", back)
        self.assertIn(self.file, back)
        self.done("ada", a)
        self.assertEqual((self.task(look)["state"], self.task(look)["member"]), ("READY", "ben"))
        self.refused("dora", join_work, f"depends on task {look}")
        self.refused("cleo", join_look, f"depends on task {look}")

        # Reviewer finishes next_ben, takes look again, and reports GO -> waiters open.
        self.assertIn(f"YOUR TASK\nTask {look} ", self.done("ben", next_ben))
        eng.report("ben", look, "GO", "fixed now", self.file)
        self.gets("dora", join_work)
        self.gets("cleo", join_look)

    def test_nogo_on_held_look_does_not_return_work_and_go_frees_machine(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = a + 1
        self.edit(look, machines=["bench"])
        self.gets("ben", look)
        self.assertEqual(self.used(), {"bench": look})
        self.edit(look, hold="wait for lead")
        out = eng.report("ben", look, "NOGO", "found issue", self.file)
        self.assertIn("STOPPED: task", out)
        self.assertEqual(self.task(a)["state"], "DONE")          # work not sent back while look is held
        self.assertEqual(self.task(look)["state"], "WAITS")
        self.edit(look, state="READY"); self.gets("ben", look)
        eng.report("ben", look, "GO", "all good", self.file)
        self.assertEqual(self.used(), {})                        # machine freed on GO

    def test_look_prompt_usage_and_reference_name_go_and_nogo(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        work_out = eng.next_task("ada")
        self.assertRegex(work_out, rf"Report: .*report .*{a} DONE ")
        self.assertNotIn("GO|NOGO", work_out)
        self.done("ada", a)

        look = a + 1
        look_out = eng.next_task("ben")
        self.assertRegex(look_out, rf"Read .* and report with: .*report .*{look} GO\|NOGO ")
        self.assertRegex(look_out, rf"Report: .*report .*{look} GO\|NOGO ")
        self.assertNotRegex(look_out, rf"report .*{look} DONE ")

        standalone = self.add("audit diff", kind="look", only=["cleo"])
        standalone_out = eng.next_task("cleo")
        self.assertRegex(standalone_out, rf"Report: .*report .*{standalone} GO\|NOGO ")

        help_out = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "--help"],
                                  capture_output=True, text=True, timeout=30).stdout
        self.assertIn("GO", help_out)
        self.assertIn("NOGO", help_out)

        with open(os.path.join(ROOT, "notes", "reference.md"), encoding="utf-8") as f:
            reference = f.read()
        self.assertIn("A look task reports `GO` or `NOGO`, not `DONE`.", reference)

    def test_old_database_tasks_go_on_without_version_bump(self):
        self.assertEqual(eng.VERSION, 7)
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look1 = a + 1
        self.gets("ben", look1)
        # Simulate a look completed with DONE before this change.
        with eng.data() as db:
            eng.store(db, look1, "DONE", "ben", "old good", self.file)
            eng.put(db, look1, state="DONE", note="old good", due=None)
        self.assertRegex(eng.stats(1), r"(?m)^ben\s+\d+ min\s+\d+ min\s+\d+ min\s+1\s")

        # Simulate a look previously marked RED before this change: re-doing work still reopens it.
        b = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", b); self.done("ada", b)
        look2 = b + 1
        self.gets("ben", look2)
        with eng.data() as db:
            eng.store(db, look2, "RED", "ben", "old red", self.file)
            eng.put(db, look2, state="RED", note="old red", due=None)
            eng.put(db, b, state="READY", member="ada", note="look is RED")
        self.gets("ada", b); self.done("ada", b)
        self.assertEqual((self.task(look2)["state"], self.task(look2)["member"]), ("READY", "ben"))
        self.gets("ben", look2)
        self.no("NOGO", eng.report, "ben", look2, "DONE", "trying old word", self.file)
        eng.report("ben", look2, "GO", "good now", self.file)
        self.assertEqual(self.task(look2)["state"], "DONE")


class LookGoNoGoLoop(Loop):
    def test_lead_notice_says_no_go_for_p1_and_p2_and_go_goes_under_know(self):
        # First P1 look NOGO (not escalated) goes into the 30-min summary with "NO GO:";
        # a second NOGO on the same look escalates immediately as NOW under decide:.
        a = self.add(needs_look=True, priority=1, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look1 = a + 1
        self.gets("ben", look1)
        eng.report("ben", look1, "NOGO", "crash on empty input", self.file)
        self.assertEqual(self.round(), [])
        got = self.round(loop.LATER)
        self.assertEqual(len(got), 1, got)
        self.assertIn("know:", got[0][3])
        self.assertIn("NO GO: crash on empty input", got[0][3])
        self.assertIn(self.file, got[0][3])

        # Second NOGO on look1 interrupts immediately under decide:.
        self.gets("ada", a); self.done("ada", a)
        self.gets("ben", look1)
        eng.report("ben", look1, "NOGO", "still crashes on empty input", self.file)
        got_second = self.round(60)
        self.assertEqual(len(got_second), 1, got_second)
        self.assertEqual(got_second[0][0], "NOW")
        self.assertIn("decide:", got_second[0][3])
        self.assertIn("NO GO: still crashes on empty input", got_second[0][3])

        # P2 look NOGO is collected and appears under know: with "NO GO:"
        b = self.add(needs_look=True, priority=2, only=["dora"], look_by=["ben"])
        self.gets("dora", b); self.done("dora", b)
        look2 = b + 1
        self.gets("ben", look2)
        eng.report("ben", look2, "NOGO", "missing check", self.file)
        self.assertEqual(self.round(60), [])
        got2 = self.round(loop.LATER)
        self.assertEqual(len(got2), 1, got2)
        self.assertIn("know:", got2[0][3])
        self.assertIn("NO GO: missing check", got2[0][3])

        # P2 look GO appears under know: with "GO:"
        self.gets("dora", b); self.done("dora", b)
        self.gets("ben", look2)
        eng.report("ben", look2, "GO", "all checks green", self.file)
        self.assertEqual(self.round(60), [])
        got3 = self.round(loop.LATER)
        self.assertEqual(len(got3), 1, got3)
        self.assertIn("know:", got3[0][3])
        self.assertIn("GO: all checks green", got3[0][3])

    def test_nogo_look_frees_reviewer_in_loop_for_both_linked_and_standalone_look(self):
        for standalone in (False, True):
            if standalone:
                look = self.add("audit", kind="look", only=["ben"])
            else:
                a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
                self.gets("ada", a); self.done("ada", a)
                look = a + 1
            self.gets("ben", look)
            eng.report("ben", look, "NOGO", "needs rework", self.file)
            c = self.add(only=["ben"])
            self.set("ben", "idle", 130)
            got = self.round(60)
            self.assertIn(("ACT", "ben", c), [n[:3] for n in got], got)
            self.assertNotIn("waits for the lead", eng.status()["plain"]["ben"])
            self.gets("ben", c); self.done("ben", c)

    def test_p2_nogo_look_with_p1_waiter_flushes_at_p1_wait(self):
        a = self.add(needs_look=True, priority=2, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = a + 1
        p1 = self.add(priority=1, after=[look], only=["dora"])
        self.gets("ben", look)
        eng.report("ben", look, "NOGO", "needs fix", self.file)
        self.now += loop.LEAD_QUIET + 10
        self.assertEqual(self.round(), [])
        got = self.round(loop.P1_WAIT)
        self.assertEqual(len(got), 1, got)
        self.assertIn("NO GO: needs fix", got[0][3])
        self.assertIn(f"priority 1 task {p1}", self.log())

    def test_stats_and_never_type_for_go_and_nogo_looks(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", a); self.done("ada", a)
        look = a + 1
        self.gets("ben", look)
        self.now += 20 * 60
        eng.report("ben", look, "NOGO", "fix bug", self.file)
        self.now += 20 * 60
        out = eng.stats(1)
        self.assertRegex(out, r"(?m)^ben\s+20 min\s+0 min\s+20 min\s+0\s")

        # Re-open, work 10 min, report GO -> 30 min worked, 0 min waited, 1 done.
        self.gets("ada", a); self.done("ada", a)
        self.gets("ben", look)
        self.now += 10 * 60
        eng.report("ben", look, "GO", "clean", self.file)
        self.now += 10 * 60
        out2 = eng.stats(2)
        self.assertRegex(out2, r"(?m)^ben\s+30 min\s+0 min\s+30 min\s+1\s")

        # Running look with a GO report already stored blocks typing in never_type.
        s = self.add("audit", kind="look", only=["cleo"])
        self.gets("cleo", s)
        with eng.data() as db:
            eng.store(db, s, "GO", "cleo", "done look", self.file)
            why = loop.never_type(db, "cleo", "idle")
        self.assertEqual(why, f"task {s} already has a GO report")


if __name__ == "__main__":
    unittest.main()
