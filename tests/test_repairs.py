"""What two first users found: looks, answers, stops, machines, names, ordinary errors."""
import json, os, shutil, sqlite3, subprocess, sys, time, unittest
from unittest import mock

from test_eng import ROOT, Case, eng


class Repairs(Case):
    def red(self, who, no, line="it is wrong"):
        return self.done(who, no, "RED", line)

    def settings(self, f):
        cfg = eng.team()
        f(cfg)
        return eng.config("lead", json.dumps(cfg))

    # 1
    def test_after_means_accepted(self):
        a = self.add(needs_look=True, look_by=["ben"]); join = self.add(after=[a], only=["dora"])
        self.gets("ada", a); self.done("ada", a); look = join + 1
        self.refused("dora", join, f"depends on task {look}")
        self.gets("ben", look); self.refused("dora", join, "depends on task")
        self.red("ben", look); self.refused("dora", join, "depends on task")
        self.assertIn("it is wrong", eng.next_task("ada")); self.assertEqual(self.task(a)["member"], "ada")
        self.done("ada", a)
        self.gets("ben", look)                                      # the same reviewer looks again, no second look task
        self.done("ben", look, "GO"); self.gets("dora", join)

    def test_work_opened_again_is_looked_at_again(self):
        a = self.add(needs_look=True, only=["ada"]); self.gets("ada", a); self.done("ada", a); self.gets("ben", a + 1); self.done("ben", a + 1, "GO")
        self.edit(a, state="READY"); self.gets("ada", a); self.done("ada", a)
        self.assertEqual((self.task(a + 1)["state"], self.task(a + 1)["member"]), ("READY", "ben"))

    def test_a_red_look_waits_for_a_busy_writer(self):
        a = self.add(needs_look=True, priority=1, only=["ada"], look_by=["ben"]); b = self.add(only=["ada"])
        self.gets("ada", a); self.assertIn(f"Task {b} ", self.done("ada", a))
        self.gets("ben", b + 1); self.red("ben", b + 1)
        self.assertEqual(self.task(a)["state"], "READY")
        self.assertIn("belongs to ada", eng.next_task("cleo"))
        self.assertIn(f"Task {a} ", self.done("ada", b))

    def test_a_red_look_frees_the_reviewer_at_once(self):
        a = self.add(needs_look=True, only=["ada"], look_by=["ben"], level="medium"); c = self.add(only=["ben"])      # the look is of its level: before c
        self.gets("ada", a); self.done("ada", a); look = c + 1
        self.gets("ben", look)
        out = self.red("ben", look)
        self.assertIn(f"YOUR TASK\nTask {c} ", out)                             # ben gets next task at once
        self.assertNotIn("waiting for the lead's answer", out)
        self.assertEqual(self.task(c)["state"], "RUNNING")
        # When ada reports DONE again, the look goes back to ben as READY
        self.gets("ada", a); self.done("ada", a)
        self.assertEqual((self.task(look)["state"], self.task(look)["member"]), ("READY", "ben"))

    # 2
    def test_answer(self):
        a = self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "A or B?")
        self.no("only lead", eng.answer, "ada", a, "B")
        self.no("empty", eng.answer, "lead", a, " ")
        eng.answer("lead", a, "take B", self.file)
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("RUNNING", "ada"))
        for text in (eng.next_task("ada"), eng.show(a)):
            self.assertRegex(text, r"Question: A or B\?\nAnswer: take B \(.*r\.md\)")
        self.no("nobody waits", eng.answer, "lead", a, "again")
        self.done("ada", a)

    def test_answer_while_the_member_does_something_else(self):
        a, b = self.add(), self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "A or B?")
        eng.answer("lead", a, "B")
        self.assertIn(f"Task {b} ", eng.next_task("ada")); self.assertIn("belongs to ada", eng.next_task("ben"))
        self.assertIn(f"Task {a} ", self.done("ada", b))

    def test_answer_when_the_machine_is_gone(self):
        a = self.add(machines=["bench"]); self.gets("ada", a); eng.report("ada", a, "QUESTION", "?"); eng.free("ada", "bench")
        b = self.add(machines=["bench"]); self.gets("ben", b); eng.answer("lead", a, "go on")
        self.refused("ada", a, f"bench belongs to task {b}"); self.done("ben", b); self.gets("ada", a)
        self.assertEqual(self.used(), {"bench": a})

    def test_answer_to_moves_a_priority_one_task_and_its_leases(self):
        cfg = eng.team()
        cfg["members"]["ben"]["name"] = "helper"
        eng.write(cfg)
        a = self.add(priority=1, machines=["bench"], minutes=30, only=["ada", "ben"])
        b = self.add(minutes=75, only=["ada"])
        self.gets("ada", a)
        eng.take("ada", "vm-1", a, "23:45")
        eng.report("ada", a, "QUESTION", "which part next?")
        before = self.task(b)
        with eng.data() as db:
            extra = db.execute("SELECT * FROM machine_use WHERE machine = 'vm-1'").fetchone()

        result = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "answer", str(a),
                                 "try part two", "--to", "helper", "--file", self.file, "--from", "lead"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("runs with helper", result.stdout)
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("RUNNING", "ben"))
        self.assertEqual(self.task(b), before)
        self.assertEqual(self.used(), {"bench": a, "vm-1": a})
        due = self.task(a)["due"]
        with eng.data() as db:
            self.assertEqual(db.execute("SELECT * FROM machine_use WHERE machine = 'vm-1'").fetchone(), extra)
            self.assertEqual(eng.col(db, "SELECT until FROM machine_use WHERE machine = 'bench'"), [due])
        self.no("belongs to task", eng.free, "ada", "bench")
        self.assertIn(f"STOPPED: task {a} was handed to helper", eng.next_task("ada"))
        self.assertIn(f"Answer: try part two ({self.file})", eng.next_task("ben"))
        self.done("ben", a)
        self.assertEqual(self.used(), {})

    def test_answer_to_moves_a_queued_priority_two_answer(self):
        a = self.add(priority=2, minutes=30, machines=["bench"])
        b = self.add(priority=3, minutes=75, only=["ada"])
        self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "which part next?")
        self.assertIn("comes first at ada", eng.answer("lead", a, "try part two"))
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("READY", "ada"))
        self.no(r"aem free bench --from lead", self.edit, a, only=["ben"])
        self.no(r"aem free bench --from lead", eng.free_task, "lead", a, "change owner")
        with self.assertRaisesRegex(SystemExit, r"aem free bench --from lead"):
            eng.main(["free", "bench", "change owner", "--from", "lead"])
        with self.assertRaisesRegex(SystemExit, r"aem free bench --from lead"):
            eng.main(["free", str(a), "--from", "lead"])
        eng.answer("lead", a, "use the attached instructions", self.file, to="ben")
        self.assertIn("try part two", eng.next_task("ben"))
        self.assertEqual(self.task(b)["state"], "RUNNING")
        self.assertEqual(self.used(), {"bench": a})

    def test_answer_to_refuses_invalid_targets_without_mutating_the_task_or_lease(self):
        a = self.add(priority=1, minutes=30, machines=["bench"], only=["ada", "ben"], level="medium")
        self.add(minutes=75, only=["ada"])
        c = self.add(priority=3, only=["ben"])
        self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "which part next?")
        self.gets("ben", c)
        before, history = self.task(a), eng.show(a)
        with eng.data() as db:
            lease = db.execute("SELECT * FROM machine_use WHERE machine = 'bench'").fetchone()
        for to, why in (("missing", "unknown member"), ("cleo", "for somebody else"), ("ben", "not free")):
            self.no(why, eng.answer, "lead", a, "try part two", to=to)
            self.assertEqual((self.task(a), eng.show(a)), (before, history))
            with eng.data() as db:
                self.assertEqual(db.execute("SELECT * FROM machine_use WHERE machine = 'bench'").fetchone(), lease)
        self.no("only lead", eng.answer, "ada", a, "part two", to="ben")
        self.no(r"300 characters.*--file FILE", eng.answer, "lead", a, "a" * 301, to="ben")
        self.assertIn(f"waiting for the lead's answer on task {a}", eng.next_task("ada"))

    def test_answer_to_rolls_back_when_another_task_holds_the_machine(self):
        a = self.add(priority=1, machines=["bench"])
        self.gets("ada", a)
        eng.report("ada", a, "QUESTION", "which part next?")
        eng.free("ada", "bench")
        b = self.add(machines=["bench"], only=["cleo"])
        self.gets("cleo", b)
        before = self.task(a), eng.show(a)
        self.no(f"bench belongs to task {b}", eng.answer, "lead", a, "part two", to="ben")
        self.assertEqual((self.task(a), eng.show(a)), before)
        self.assertEqual(self.used(), {"bench": b})

    # 3
    def test_next_prints_the_running_task_again(self):
        a = self.add(done_when="all is green"); first = eng.next_task("ada")
        self.assertEqual(eng.next_task("ada"), first); self.assertIn("all is green", first); self.assertRegex(first, f"Report: .*report .*{a} ")

    # 4
    def test_a_stop(self):
        a = self.add(machines=["bench"]); b = self.add(); self.gets("ada", a)
        self.edit(a, hold="the bench is needed")
        out = eng.next_task("ada")
        self.assertIn(f"STOPPED: task {a}: the bench is needed", out)
        self.assertNotIn(f"Task {b} ", out)
        self.assertEqual(self.used(), {"bench": a})
        eng.later("ada", a, "now", self.file)
        self.gets("ada", b)
        self.edit(a, state="READY")
        self.assertIn("belongs to ada", eng.next_task("ben"))
        c = self.add(priority=1, never=["ben"])
        self.assertIn(f"Task {a} ", self.done("ada", b))           # first, before the more urgent one
        self.assertIn("the bench is needed", eng.show(a)); self.assertEqual(self.task(c)["state"], "READY")

    def test_the_lead_can_give_it_to_another(self):
        a = self.add(); self.gets("ada", a); self.edit(a, hold="x"); self.edit(a, only=["ben"], state="READY")
        self.refused("ada", a, "somebody else"); self.gets("ben", a)

    def test_a_stop_without_other_work(self):
        a = self.add(); self.gets("ada", a); self.edit(a, hold="wait")
        self.assertIn(f"{a} now --file", eng.next_task("ada"))
        eng.report("ada", a, "QUESTION", "why?"); self.assertEqual(self.task(a)["hold"], "wait")       # it stays stopped
        self.no("nobody waits", eng.answer, "lead", a, "so"); self.edit(a, state="READY")
        self.no("was not started", self.done, "ada", a)

    def test_a_report_does_not_end_a_stop(self):
        a = self.add(machines=["bench"], needs_look=True); b = self.add(after=[a]); self.gets("ada", a)
        self.edit(a, hold="the lead says stop")
        for state in ("GREEN", "RED", "DONE"):
            out = self.done("ada", a, state, f"it is {state}")
            self.assertIn(f"stored: task {a} {state}", out); self.assertEqual(out.count("STOPPED: task"), 1)
            self.assertEqual((self.task(a)["state"], self.task(a)["hold"]), ("WAITS", "the lead says stop"))
        self.refused("ben", b, f"depends on task {a}"); self.assertEqual(self.used(), {"bench": a})
        self.assertNotIn("Second look", eng.screen(eng.status()))
        self.edit(a, state="READY"); self.assertIn("it is DONE", eng.next_task("ada"))
        self.done("ada", a); self.assertEqual(self.task(a)["state"], "DONE")

    def test_the_member_hears_that_its_task_is_dropped(self):
        a, b = self.add(), self.add(only=["ada"]); self.edit(b, hold="later"); self.gets("ada", a); self.edit(a, state="DROPPED"); self.edit(b, state="READY")
        self.assertNotIn("STOPPED", eng.next_task("ben"))
        self.assertRegex(eng.next_task("ada"), rf"STOPPED: task {a} was dropped(.*\n)+Task {b} ")
        self.assertNotIn("STOPPED", eng.next_task("ada"))                       # once is enough

    def test_the_member_hears_that_somebody_else_has_its_task(self):
        a, b = self.add(priority=1), self.add(only=["ada"]); self.gets("ada", a); self.edit(a, hold="wrong plan")
        self.edit(a, only=["ben"], state="READY"); self.gets("ben", a)
        self.assertRegex(eng.next_task("ada"), rf"STOPPED: task {a} is for somebody else now(.*\n)+Task {b} ")

    def test_the_member_hears_that_its_machine_is_taken(self):
        a = self.add(machines=["bench"]); self.gets("ada", a); eng.free("lead", "bench", True)
        self.assertIn("bench was taken from you", self.done("ada", a, "GREEN"))
        self.assertNotIn("bench was taken", eng.next_task("ada"))
        b = self.add(machines=["bench"]); self.gets("ben", b); eng.free("ben", "bench")
        self.assertNotIn("bench was taken", eng.next_task("ben"))               # its own act

    def test_next_names_an_open_question(self):
        a = self.add(); self.gets("ada", a); out = eng.report("ada", a, "QUESTION", "A or B?")
        for text in (out, eng.next_task("ada")):
            self.assertRegex(text, f"waiting for the lead's answer on task {a}\nNO TASK FITS")
        b = self.add(); self.assertRegex(eng.next_task("ada"), f"answer on task {a}\nYOUR TASK\nTask {b} ")
        self.assertNotIn("waiting for", eng.next_task("ben")); eng.answer("lead", a, "B"); self.assertNotIn("waiting for", eng.next_task("ada"))

    def test_take_shows_the_day_when_it_is_tomorrow(self):
        a = self.add(); self.gets("ada", a); soon, past = (time.strftime("%H:%M", time.localtime(time.time() + s)) for s in (120, -120))
        self.assertRegex(eng.take("ada", "bench", a, past), rf"until \d\d-\d\d {past}$")
        self.assertIn(f"bench is yours until {eng.hm(eng.clock(soon))}", eng.take("ada", "bench", a, soon))

    def test_next_names_the_side_tasks(self):
        a = self.add("a long watch", side=True, priority=2); self.gets("ada", a)
        b = self.add(priority=1); self.gets("ada", b)
        self.assertIn(f"Side task {a} runs with you too: a long watch", eng.next_task("ada"))
        self.assertIn(f"Side task {a} ", self.done("ada", b)); self.assertNotIn("Side task", eng.next_task("ben"))

    def test_an_answer_starts_nothing_for_a_member_that_is_out(self):
        a = self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "?")
        self.settings(lambda c: c["members"]["ada"].update(out="no quota"))
        self.assertIn("comes first", eng.answer("lead", a, "B")); self.assertEqual(self.task(a)["state"], "READY")

    def test_no_member_of_an_open_task_goes(self):
        gone = lambda c: c["members"].pop("ada")
        a = self.add(); self.gets("ada", a); eng.report("ada", a, "QUESTION", "?"); self.no("members.ada", self.settings, gone)
        eng.answer("lead", a, "B"); self.red("ada", a); self.no("members.ada", self.settings, gone)
        self.edit(a, state="READY"); self.no("members.ada", self.settings, gone)
        self.edit(a, only=["ben"]); self.settings(gone); self.gets("ben", a)

    def test_work_of_a_member_that_is_gone_comes_back_for_anybody(self):
        a = self.add(needs_look=True); self.gets("ada", a); self.done("ada", a); self.gets("ben", a + 1)
        self.settings(lambda c: c["members"].pop("ada")); self.red("ben", a + 1); self.gets("cleo", a)
        self.done("cleo", a); self.gets("ben", a + 1); self.done("ben", a + 1, "GO"); self.edit(a, state="READY")
        self.settings(lambda c: c["members"].pop("ben")); self.gets("cleo", a); self.done("cleo", a); self.assertIsNone(self.task(a + 1)["member"])

    def test_a_look_that_nobody_can_take(self):
        self.no("nobody can look", self.add, only=["ada"], look_by=["ada"])
        a = self.add(needs_look=True); self.gets("ada", a); self.done("ada", a)
        self.no(f"task {a + 1} is its look", self.edit, a, look_by=["dora"])

    def test_a_time_of_another_day_shows_its_day(self):
        now = time.time(); self.assertRegex(eng.hm(now), r"^\d\d:\d\d$"); self.assertRegex(eng.hm(now + 86400), r"^\d\d-\d\d \d\d:\d\d$")

    def test_odd_input_is_an_ordinary_error(self):
        bad = os.path.join(self.dir, "bad.json")
        with open(bad, "wb") as f:
            f.write(b"\xff\xfe{")
        for args in (["config", bad, "--from", "lead"], ["show", "9" * 20], ["add", "x", "--kind", "read", "--minutes", "9" * 12, "--from", "lead"]):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *args], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(r.returncode, 0); self.assertNotIn("Traceback", r.stderr)

    def test_a_running_task_is_not_given_away_silently(self):
        a = self.add(); self.gets("ada", a)
        self.no("runs with ada. First --hold", self.edit, a, only=["ben"]); self.no("runs with ada", self.edit, a, never=["ada"])
        self.edit(a, only=["ada", "ben"]); self.assertEqual(self.task(a)["state"], "RUNNING")

    def test_no_hold_on_an_ended_task(self):
        a = self.add(); self.gets("ada", a); self.done("ada", a)
        self.no("DONE", self.edit, a, hold="x")

    # 5
    def test_force(self):
        a = self.new_team("a", machines_db="../s.db"); n = self.add(machines=["bench"]); self.gets("ada", n)
        self.new_team("b", machines_db="../s.db")
        self.no("belongs to", eng.free, "lead", "bench"); self.no("only lead", eng.free, "ada", "bench", True)
        eng.free("lead", "bench", True); self.gets("ada", self.add(machines=["bench"]))

    def test_only_force_frees_the_machine_of_a_team_that_is_gone(self):
        a = self.new_team("a", machines_db="../s.db"); self.gets("ada", self.add(machines=["bench"]))
        self.new_team("b", machines_db="../s.db"); n = self.add(machines=["bench"]); self.refused("ada", n, "belongs to")
        os.rename(a, a + "2"); self.refused("ada", n, "its folder isn't there")
        self.assertRegex(eng.screen(eng.status()), "bench .*its folder isn't there")
        os.environ["ENG_DIR"] = a + "2"; self.assertEqual(self.used(), {"bench": 1}); self.assertNotIn("isn't there", eng.screen(eng.status()))
        os.environ["ENG_DIR"] = os.path.join(self.dir, "b"); eng.free("lead", "bench", True); self.gets("ada", n)

    def test_a_moved_folder_keeps_its_machines(self):
        a = self.new_team("a"); n = self.add(machines=["bench"]); self.gets("ada", n)
        os.rename(a, a + "2"); os.environ["ENG_DIR"] = a + "2"
        self.assertEqual(self.used(), {"bench": n}); self.done("ada", n); self.assertEqual(self.used(), {})

    def test_a_copied_folder_leaves_the_machines_alone(self):
        a = self.new_team("a", machines_db="../s.db"); n = self.add(machines=["bench"]); self.gets("ada", n)
        shutil.copytree(a, a + "2"); os.environ["ENG_DIR"] = a + "2"; self.refused("ben", self.add(machines=["bench"]), "bench belongs to")
        os.environ["ENG_DIR"] = a; self.assertEqual(eng.status()["machines"]["bench"]["task"], n)

    def test_machines_of_a_task_that_does_not_run(self):
        a = self.add(); self.edit(a, machines=["bench"]); self.assertEqual(self.used(), {})
        self.gets("ada", a); self.edit(a, hold="x")
        self.no("still holds bench", self.edit, a, state="READY", only=["ben"])                        # ada's things may still run there

    def test_a_machine_taken_by_hand_stays_in_the_settings(self):
        a = self.add(); self.gets("ada", a); eng.take("ada", "bench", a, "23:45")
        self.no("machines.bench: can't go, it is in use", self.settings, lambda c: c["machines"].pop("bench"))

    def test_machines_of_a_running_task(self):
        a = self.add(machines=["vm-1"]); self.gets("ada", a); b = self.add(machines=["bench"]); self.gets("ben", b)
        self.no("bench belongs", self.edit, a, machines=["bench"]); self.assertEqual(self.used(), {"vm-1": a, "bench": b})
        self.edit(a, machines=["vm-2"]); self.assertEqual(self.used(), {"vm-2": a, "bench": b})
        self.no("machines_db: can't change", self.settings, lambda c: c.update(machines_db="../s.db"))

    # 6
    def test_drop(self):
        a = self.add(); b = self.add(after=[a]); self.no(f"task {b} waits for it", self.edit, a, state="DROPPED")
        self.edit(b, after=[]); self.edit(a, state="DROPPED")

    def test_names_in_only_and_never(self):
        self.add(only=["cleo"]); n = self.add(never=["blue"])
        self.no("members.cleo: can't go", self.settings, lambda c: c["members"].pop("cleo"))
        self.no("members.blue: can't go", self.settings, lambda c: c["members"].pop("dora"))
        self.edit(n, never=[]); self.settings(lambda c: c["members"].pop("dora"))

    # 7
    def test_a_look_comes_after_the_work_and_never_becomes_it(self):
        a = self.add(); b = self.add(kind="look", look_at=[a], priority=1)
        self.edit(a, hold="x"); self.refused("ben", b, f"depends on task {a}")
        self.no("wait for itself", self.edit, a, after=[b])
        self.edit(a, state="READY"); self.gets("ada", a); self.done("ada", a); self.gets("ben", b); self.red("ben", b)
        self.edit(a, state="READY", only=["red"]); self.assertIn("you looked at it", eng.next_task("ben"))

    # 8
    def test_no_traceback(self):
        def run(*a):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a], capture_output=True, text=True, timeout=60)
            self.assertRegex(r.stderr, r"\ANOT DONE: [^\n]*\n(  [^\n]*\n)*\Z"); return r.stderr
        file = os.path.join(self.team, "team.json")
        with open(file) as f: good = f.read()
        for bad, says in (("{,", "team.json"), (good.replace('"look"', '"lok"'), "kinds.look"), ("[]", "an object")):
            with open(file, "w") as f: f.write(bad)
            self.assertIn(says, run("next", "--from", "ada"))
        with open(file, "w") as f: f.write(good)
        with eng.data() as db: db.execute("PRAGMA user_version = 99")
        self.assertIn("version", run("status"))
        with open(os.path.join(self.team, "eng.db"), "w") as f: f.write("no database at all" * 99)
        self.assertIn("database", run("status"))

    def test_an_older_database_is_brought_up_and_keeps_its_tasks(self):
        a = self.add("old work"); self.gets("ada", a)
        db = sqlite3.connect(os.path.join(self.team, "eng.db")); tables = "SELECT name, sql FROM sqlite_master ORDER BY name"
        new = db.execute(tables).fetchall()
        from store.rollback import restore_v6
        db.execute("BEGIN EXCLUSIVE")
        restore_v6(db)
        db.execute("DROP TABLE message"); db.execute("DROP TABLE old_name"); [db.execute(f"ALTER TABLE notice DROP COLUMN {c}") for c in ("typed", "types")]; db.execute("ALTER TABLE task DROP COLUMN look_level"); db.execute("ALTER TABLE task DROP COLUMN continues"); db.execute("PRAGMA user_version = 1"); db.commit(); db.close()
        self.assertIn("old work", eng.next_task("ada")); self.edit(a, state="DROPPED"); self.assertIn("was dropped", eng.next_task("ada"))
        db = sqlite3.connect(os.path.join(self.team, "eng.db")); self.addCleanup(db.close)
        self.assertEqual((db.execute(tables).fetchall(), db.execute("PRAGMA user_version").fetchone()[0]), (new, eng.VERSION))

    def test_a_locked_database(self):
        self.add(); other = sqlite3.connect(os.path.join(self.team, "eng.db")); self.addCleanup(other.close); other.execute("BEGIN IMMEDIATE")
        with mock.patch("eng.PATIENCE", 0.1), self.assertRaises(SystemExit) as e: eng.main(["status"])
        self.assertIn("NOT DONE: the database", str(e.exception))

    # small
    def test_look_by(self):
        a = self.add(look_by=["cleo"], level="high"); self.gets("ada", a); self.done("ada", a)
        self.refused("ben", a + 1, "somebody else"); self.gets("cleo", a + 1)

    def test_not_before(self):
        now = time.time(); a = self.add(not_before=time.strftime("%H:%M", time.localtime(now + 3600)))
        self.refused("ada", a, "not before")
        with mock.patch("time.time", lambda: now + 3700): self.gets("ada", a)

    def test_out(self):
        a = self.add(); self.settings(lambda c: c["members"]["ada"].update(out="no quota")); self.refused("ada", a, "you are out: no quota")

    def test_the_leads_pane(self):
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": "%9"}))
        with mock.patch.dict(os.environ, TMUX_PANE="%9"): self.assertEqual(eng.me(None), "lead")
        self.no("meta.lead_panes.ada", self.settings, lambda c: c["meta"].update(lead_panes={"ada": "%8"}))
        self.no(r"members.ada.state\[1\]", self.settings, lambda c: c["members"]["ada"].update(state=["x", 3]))
        self.no("members.ada.pane", self.settings, lambda c: c["members"]["ada"].update(pane="%9"))

    def test_show_has_every_flag(self):
        a = self.add(needs_look=True, look_by=["cleo"], side=True, minutes=30, never=["blue"])
        for word in ("Needs a look: by cleo", "Side task", "Minutes: 30", "Never: blue"): self.assertIn(word, eng.show(a))

    def test_nonsense_is_refused(self):
        self.no("minutes", self.add, minutes=0); self.no("title", self.add, title=" ")

    def test_done_twice_prints_the_next_task(self):
        a, b = self.add(), self.add(); self.gets("ada", a); self.done("ada", a); self.assertIn(f"Task {b} ", self.done("ada", a))

    def test_a_question_on_a_red_stays_red(self):
        a = self.add(); self.gets("ada", a); self.red("ada", a); eng.report("ada", a, "QUESTION", "and now?")
        self.assertEqual(self.task(a)["state"], "RED"); eng.answer("lead", a, "try C"); self.assertEqual(self.task(a)["state"], "RUNNING")

    def test_free_task_hands_running_task_back_never_for_same_member(self):
        a = self.add(); self.gets("ada", a)
        self.no("does not run with you", eng.free_task, "ben", a, "not mine")
        self.no("empty", eng.free_task, "ada", a, "  ")
        # CLI invocation: eng free TASK "WHY"
        r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "free", str(a), "need another box", "--from", "ada"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.task(a)["state"], self.task(a)["member"]), ("READY", None))
        self.refused("ada", a, "somebody else")                                 # never for ada again
        self.gets("ben", a)                                                     # another member can take it
        with eng.data() as db:
            notices = eng.col(db, "SELECT text FROM notice WHERE task = ? AND mark = 'NOW'", a)
        self.assertTrue(any("need another box" in t for t in notices), notices)
        # Task holding a machine must free the machine first
        b = self.add(machines=["bench"]); self.gets("cleo", b)
        self.no("still holds bench", eng.free_task, "cleo", b, "cannot run")
        eng.free("cleo", "bench")
        eng.free_task("cleo", b, "cannot run")
        self.assertEqual(self.task(b)["state"], "READY")


if __name__ == "__main__":
    unittest.main()
