"""python3 -m unittest discover tests. Each test has its own folder. ROUNDS sets the rounds of the race (200)."""
import json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "eng"))
import eng


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        os.environ["TMUX_TMPDIR"] = self.dir            # never the tmux server that people use
        self.team = self.new_team("one")
        self.file = os.path.join(self.dir, "r.md")
        with open(self.file, "w") as f:
            f.write("a report")

    def new_team(self, name, **more):
        """Makes a team's folder and settings, and goes there."""
        os.environ["ENG_DIR"] = os.path.join(self.dir, name)
        with open(os.path.join(ROOT, "team.example.json")) as f:
            cfg = {**json.load(f), **more}
        cfg["members"] = {m["name"]: {k: v for k, v in m.items() if k not in ("first", "takes_first", "rest_minutes")} for m in cfg["members"].values()}         # name and id differ in test_shuffle.py
        cfg["meta"]["project"] = name
        eng.init(); eng.config(None, json.dumps(cfg))
        return os.environ["ENG_DIR"]

    def add(self, title="a job", **k):
        out = eng.change("lead", None, {"kind": "read", "title": title, **k})
        return int(re.search(r"Task (\d+)", out)[1])

    def edit(self, no, **k): return eng.change("lead", no, k)
    def done(self, who, no, state="DONE", line="it is so"): return eng.report(who, no, state, line, self.file)

    def task(self, no):
        with eng.data() as db:
            return dict(eng.get(db, no))

    def used(self):
        with eng.data() as db:
            return {m: t for m, t in db.execute("SELECT machine, task FROM machine_use")}

    def gets(self, who, no):
        self.assertIn(f"YOUR TASK\nTask {no} ", eng.next_task(who))

    def refused(self, who, no, why):
        out = eng.next_task(who)
        self.assertNotIn("YOUR TASK", out)
        self.assertRegex(out, rf"  {no}: .*{re.escape(why)}")
        self.assertEqual(self.task(no)["state"], "READY")

    def no(self, why, f, *a, **k):
        with self.assertRaisesRegex(eng.No, why):
            f(*a, **k)


class Reports(Case):
    def test_done_ends_the_task_and_gives_the_next(self):
        a, b = self.add(), self.add()
        self.gets("ada", a)
        out = self.done("ada", a)
        self.assertIn(f"Task {b} ", out)
        self.assertEqual([self.task(n)["state"] for n in (a, b)], ["DONE", "RUNNING"])
        self.assertIn(self.file, eng.show(a))

    def test_green_goes_on(self):
        a = self.add(); self.add(); self.gets("ada", a)
        before = self.task(a)
        self.assertEqual(self.done("ada", a, "GREEN"), f"stored: task {a} GREEN")
        self.assertEqual(self.task(a), before)

    def test_red_gives_no_task(self):
        a = self.add(); self.add(); self.gets("ada", a)
        self.assertNotIn("YOUR TASK", self.done("ada", a, "RED"))
        self.assertEqual(self.task(a)["state"], "RED")

    def test_question_waits_and_offers_another_and_can_still_end(self):
        a, b = self.add(), self.add(); self.gets("ada", a)
        self.assertIn(f"Task {b} ", eng.report("ada", a, "QUESTION", "A or B?"))
        self.assertEqual((self.task(a)["state"], self.task(a)["note"]), ("WAITS", "A or B?"))
        self.done("ada", a)
        self.assertEqual(self.task(a)["state"], "DONE")

    def test_refused_reports_change_nothing(self):
        a = self.add(); self.gets("ada", a)
        empty = os.path.join(self.dir, "e.md"); open(empty, "w").close()
        before = eng.show(a)
        self.no("missing or empty", eng.report, "ada", a, "DONE", "x", empty)
        self.no("missing or empty", eng.report, "ada", a, "GREEN", "x", empty + "no")
        self.no("needs --file", eng.report, "ada", a, "DONE", "x")
        self.no("needs --file", eng.report, "ada", a, "RED", "x")
        self.no("empty or over", eng.report, "ada", a, "GREEN", " ")
        self.no("empty or over", eng.report, "ada", a, "GREEN", "x" * 301)
        self.no("one of", eng.report, "ada", a, "FINE", "x")
        self.no("belongs to ada", self.done, "ben", a)
        self.no("was not started", self.done, "ben", self.add())
        self.no("no task 99", self.done, "ben", 99)
        self.assertEqual(eng.show(a), before)

    def test_a_late_addition_leaves_it_done(self):
        a = self.add(needs_look=True); self.gets("ada", a); self.done("ada", a)
        self.assertIn("stays DONE", self.done("ada", a, "RED"))
        self.assertEqual(self.task(a)["state"], "DONE")
        self.no("no task", self.task, a + 2)                        # and no second look twice


class Choice(Case):
    def test_priority_then_the_harder_then_the_older(self):
        c, b, a, d = self.add(priority=2, level="high"), self.add(priority=1, never=["blue"]), self.add(priority=1, level="high", never=["blue"]), self.add(priority=1, never=["blue"])
        for no in (a, b, d, c):
            self.gets("ada", no); eng.report("ada", no, "RED", "x", self.file)

    def test_leaves_a_task_to_who_comes_first(self):
        cfg = eng.team(); cfg["members"]["dora"]["first"] = True; eng.config("lead", json.dumps(cfg))
        shared, own = self.add(priority=1), self.add(priority=1, only=["red"])
        self.gets("ada", own); self.gets("dora", shared)

    def test_level(self):
        a = self.add(level="medium")
        self.refused("cleo", a, "its level is medium")
        self.edit(a, only=["red"]); self.refused("cleo", a, "level")
        self.edit(a, only=["cleo"]); self.gets("cleo", a)

    def test_only_and_never(self):
        a = self.add(only=["blue"]); self.refused("ada", a, "somebody else")
        self.edit(a, only=[], never=["ada"]); self.refused("ada", a, "somebody else")
        self.gets("ben", a)

    def test_after(self):
        a = self.add(only=["ada"]); b = self.add(after=[a])
        self.refused("ben", b, f"depends on task {a}")
        self.gets("ada", a); self.refused("ben", b, f"depends on task {a}"); self.done("ada", a)
        self.gets("ada", b) if self.task(b)["state"] == "READY" else self.assertEqual(self.task(b)["member"], "ada")

    def test_an_edit_replaces_the_list(self):
        a = self.add(hold="x"); b = self.add(after=[a], machines=["bench"])
        self.edit(b, after=[], machines=["vm-1"])
        self.gets("ada", b); self.assertEqual(self.used(), {"vm-1": b})

    def test_no_circle(self):
        a = self.add(); b = self.add(after=[a]); c = self.add(after=[b])
        self.no("wait for itself", self.edit, a, after=[c])
        self.no("wait for itself", self.edit, a, after=[a])
        self.gets("ada", a)

    def test_higher_priority_main_can_start_beside_side_task(self):
        a = self.add(side=True, priority=2); self.gets("ada", a)
        b = self.add(priority=1); c = self.add()
        self.gets("ada", b)
        self.gets("ada", b)
        self.assertEqual(self.task(c)["state"], "READY")

    def test_a_side_task_starts_beside_a_running_task(self):
        a = self.add(); self.gets("ada", a)
        s = self.add("first watch", side=True); t = self.add("second watch", side=True); b = self.add()
        out = eng.next_task("ada")
        self.assertIn(f"Task {a} ", out); self.assertIn(f"Task {s} ", out)
        self.assertEqual([self.task(n)["state"] for n in (a, s, t, b)], ["RUNNING", "RUNNING", "READY", "READY"])
        eng.next_task("ada"); self.assertEqual([self.task(n)["state"] for n in (t, b)], ["READY", "READY"])

    def test_one_side_task_at_a_time(self):
        a = self.add(side=True); self.gets("ada", a); b = self.add(side=True)
        self.assertIn("one side task at a time", eng.next_task("ada"))
        self.assertEqual(self.task(b)["state"], "READY")

    def test_an_answer_starts_no_second_side_task(self):
        a = self.add(side=True); self.gets("ada", a); eng.report("ada", a, "QUESTION", "?")
        b = self.add(side=True); self.gets("ada", b)
        self.assertIn("comes first", eng.answer("lead", a, "B")); self.assertEqual(self.task(a)["state"], "READY")

    def test_running_at_most(self):
        for who in ("ada", "ben"):
            self.gets(who, self.add(priority=3))
        last = self.add(priority=3)
        self.refused("cleo", last, "2 tasks of priority 3 run already")
        self.edit(last, priority=2); self.gets("cleo", last)

    def test_hold(self):
        a = self.add(hold="the owner's yes")
        self.assertIn("no task is READY", eng.next_task("ada"))
        self.assertIn("the owner's yes", eng.screen(eng.status()))
        self.edit(a, state="READY"); self.gets("ada", a)


class Look(Case):
    def test_nobody_looks_at_own_work(self):
        a = self.add(needs_look=True); self.gets("ben", a)
        self.assertIn("looks at your own work", self.done("ben", a))
        self.refused("ben", a + 1, "own work"); self.gets("ada", a + 1)

    def test_nor_who_worked_on_it_before(self):
        a = self.add(needs_look=True); self.gets("ada", a)
        self.edit(a, state="WAITS"); self.edit(a, state="READY", only=["ben"])
        self.gets("ben", a); self.done("ben", a)
        self.refused("ada", a + 1, "own work")

    def test_a_look_added_by_hand(self):
        a = self.add(); self.gets("ada", a); self.done("ada", a)
        b = self.add(kind="look", look_at=[a])
        self.refused("ada", b, "own work"); self.gets("ben", b)

    def test_only_when_asked(self):
        a = self.add(); self.gets("ada", a); self.done("ada", a)
        self.no("no task", self.task, a + 1)


class Machines(Case):
    def test_goes_with_the_task(self):
        a, b = self.add(machines=["bench"], minutes=30), self.add(machines=["bench"])
        self.gets("ada", a); self.assertEqual(self.used(), {"bench": a})
        self.assertAlmostEqual(self.task(a)["due"], time.time() + 1800, delta=60)
        self.refused("ben", b, f"bench belongs to task {a}")
        self.done("ada", a)
        self.assertEqual(self.used(), {"bench": b})                 # free by itself, so ada got b

    def test_question_and_red_keep_it(self):
        for state in ("QUESTION", "RED"):
            a = self.add(machines=["bench"]); self.gets("ada", a)
            self.assertIn("bench stays yours", self.done("ada", a, state))
            self.assertEqual(self.used(), {"bench": a})
            self.no("still holds bench", self.edit, a, state="DROPPED")
            self.no("belongs to task", eng.free, "ben", "bench")
            eng.free("ada" if state == "RED" else "lead", "bench"); self.assertEqual(self.used(), {})

    def test_by_hand(self):
        a, b = self.add(), self.add(); self.gets("ada", a); self.gets("ben", b)
        eng.take("ada", "bench", a, "23:45")
        self.assertIn("until 23:45", eng.screen(eng.status()))
        self.no("belongs to task", eng.take, "ben", "bench", b, "23:45")
        self.no("does not run with you", eng.take, "ben", "vm-1", a, "23:45")
        self.no("the machines are", eng.take, "ben", "toaster", b, "23:45")
        self.no("not a time", eng.take, "ben", "vm-1", b, "soon")
        eng.take("ada", "bench", a, "23:50"); self.assertEqual(self.used(), {"bench": a})
        self.no("not in use", eng.free, "ada", "vm-1")

    def test_group(self):
        a = self.add(); self.gets("ada", a)
        eng.take("ada", "vm-1", a, "23:45"); eng.take("ada", "vm-2", a, "23:45")
        self.no("only 2 machines of vm", eng.take, "ada", "vm-3", a, "23:45")
        self.refused("ben", self.add(machines=["vm-3"]), "only 2 machines of vm")

    def test_clock_is_the_next_one(self):
        for ahead in (-120, 120):
            text = time.strftime("%H:%M", time.localtime(time.time() + ahead))
            self.assertTrue(0 < eng.clock(text) - time.time() <= 25 * 3600)


class Lead(Case):
    def test_only_the_lead(self):
        a = self.add()
        self.no("only lead", eng.change, "ada", None, {"kind": "read", "title": "x"})
        self.no("only lead", eng.change, "ada", a, {"priority": 1})

    def test_unknown_words(self):
        for k in ({"kind": "x"}, {"level": "x"}, {"machines": ["x"]}, {"only": ["x"]}, {"never": ["x"]}):
            self.no("unknown", self.add, **k)
        self.no("no task 99", self.add, after=[99])
        self.assertIn("0 done", eng.screen(eng.status())); self.no("no task", self.task, 1)     # nothing half added

    def test_a_running_task_is_not_given_again(self):
        a = self.add(); self.gets("ada", a)
        self.no("it runs with ada", self.edit, a, state="READY")

    def test_command_line(self):
        def run(*a, ok=True):
            r = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a], capture_output=True, text=True, env={**os.environ, "TMUX_PANE": "%1"})
            self.assertEqual(r.returncode == 0, ok, r.stderr)
            return r.stdout + r.stderr
        run("add", "a job", "--kind", "code", "--machines", "bench,vm-1", "--needs-look", "--never", "blue", "--done-when", "all is green", "--from", "lead")
        run("edit", "1", "--no-needs-look", "--priority", "1", "--from", "lead")
        self.assertIn("Task 1 (priority 1, code, medium)", run("next"))             # %1 is ada
        self.assertIn("all is green", run("show", "1"))
        run("free", "vm-1"); run("take", "vm-2", "1", "23:45")
        self.assertRegex(run("status"), r"ada +1 a job")
        self.assertEqual(json.loads(run("status", "--json"))["members"]["ada"], [1])
        self.assertIn("NOT DONE: DONE needs --file", run("report", "1", "DONE", "x", ok=False))
        self.assertIn("NO TASK FITS", run("report", "1", "DONE", "x", "--file", self.file))
        self.assertIn("not a member", run("next", "--from", "zoe", ok=False))


class Settings(Case):
    def cfg(self): return eng.team()

    def test_each_fault_has_its_place(self):
        good = self.cfg()
        def wrong(place, f, cfg=None):
            cfg = json.loads(json.dumps(good)); f(cfg)
            self.no(r"nothing was changed\n(.*\n)*  " + re.escape(place) + ":", eng.config, "lead", json.dumps(cfg))
            self.assertEqual(self.cfg(), good)
        m = lambda c: c["members"]["ada"]
        for place, f in {
            "meta": lambda c: c.pop("meta"), "meta.lead": lambda c: c["meta"].update(lead=[]), "meta.lead[0]": lambda c: c["meta"].update(lead=[1]),
            "meta.project": lambda c: c["meta"].update(project=" "), "levels": lambda c: c.update(levels="low"), "colour": lambda c: c.update(colour="x"),
            "kinds.read.level": lambda c: c["kinds"]["read"].update(level="x"), "kinds.look": lambda c: c["kinds"].pop("look"), "kinds.code.helper": lambda c: c["kinds"]["code"].pop("helper"),
            "members.ada.levels[1]": lambda c: m(c).update(levels=["low", "x"]), "members.ada.levles": lambda c: m(c).update(levles=[]), "members.ada.first": lambda c: m(c).update(first="yes"), "members.ada.takes_first": lambda c: m(c).update(takes_first="high"), "members.ben.takes_first[0]": lambda c: c["members"]["ben"].update(takes_first=["high"]), "members.ada.rest_minutes": lambda c: m(c).update(rest_minutes=0),
            "members.ada.group": lambda c: m(c).update(group="ben"), "members.ben.pane": lambda c: c["members"]["ben"].update(pane="%1"), "members.ada": lambda c: c["members"].update(ada=3),
            "machines.vm-1.group": lambda c: c["machines"]["vm-1"].update(group="x"), "limits.machine_groups.vm": lambda c: c["limits"]["machine_groups"].update(vm=True),
            "limits.running_at_most.9": lambda c: c["limits"]["running_at_most"].update({"9": 1}), "limits.running_at_most.3": lambda c: c["limits"]["running_at_most"].update({"3": -1})}.items():
            with self.subTest(place):
                wrong(place, f)
        self.no("not JSON.*line 1", eng.config, "lead", "{,}")
        self.no("team.json: must be an object", eng.config, "lead", "[]")

    def test_only_the_lead_changes_them(self):
        self.no("only lead", eng.config, "ada", json.dumps(self.cfg()))
        self.no("only lead", eng.config, None, json.dumps(self.cfg()))

    def test_new_settings_count_at_once(self):
        a = self.add(level="medium"); self.refused("cleo", a, "level")
        cfg = self.cfg(); cfg["members"]["cleo"]["levels"].append("medium")
        eng.config("lead", json.dumps(cfg)); self.gets("cleo", a)

    def test_running_work_stays_possible(self):
        a = self.add(machines=["bench"]); self.gets("ada", a)
        for part, name in (("members", "ada"), ("machines", "bench"), ("kinds", "read"), ("levels", "low")):
            cfg = self.cfg()
            if part == "levels":
                cfg = json.loads(json.dumps(cfg).replace('"low"', '"easy"'))
            else:
                del cfg[part][name]
            self.no(rf"{part}\.{name}: can't go, task {a}", eng.config, "lead", json.dumps(cfg))
        self.done("ada", a)
        b = self.add(machines=["vm-1"])                             # not started yet
        cfg = self.cfg(); del cfg["machines"]["vm-1"]
        self.no(rf"machines\.vm-1: can't go, task {b}", eng.config, "lead", json.dumps(cfg))
        self.edit(b, state="DROPPED")
        cfg = self.cfg(); del cfg["members"]["ada"], cfg["machines"]["bench"]; eng.config("lead", json.dumps(cfg))


class Teams(Case):
    def test_side_by_side(self):
        a = self.add("of one", machines=["bench"]); self.gets("ada", a)
        two = self.new_team("two")
        b = self.add("of two", machines=["bench"]); self.assertEqual(a, b)          # same number, same names
        self.gets("ada", b); self.done("ada", b)
        os.environ["ENG_DIR"] = self.team
        self.assertEqual((self.task(a)["title"], self.task(a)["state"], self.used()), ("of one", "RUNNING", {"bench": a}))
        self.assertEqual(sorted(os.listdir(two)), [".gitignore", "eng.db", "machines.db", "team.json"])

    def test_shared_machines(self):
        a = self.new_team("a", machines_db="../shared.db"); n = self.add(machines=["bench"]); self.gets("ada", n)
        b = self.new_team("b", machines_db="../shared.db"); own = self.add(); n2 = self.add(machines=["bench"])
        self.assertEqual(n, own)                                    # same number in both teams
        self.gets("ada", own)
        self.assertIn("bench belongs to task 1 of a", eng.next_task("ben"))
        self.no("belongs to task 1 of a", eng.take, "ada", "bench", own, "23:45")
        self.no("belongs to task 1 of a", eng.free, "lead", "bench")
        self.done("ada", own)                                       # ends nothing of the other team
        self.assertIn("task 1 of a", eng.screen(eng.status()))
        os.environ["ENG_DIR"] = a; self.done("ada", n)
        os.environ["ENG_DIR"] = b; self.gets("ada", n2)

    def test_one_lock_for_all_teams_that_share(self):
        self.new_team("a", machines_db="../shared.db")
        with eng.data():
            other = sqlite3.connect(os.path.join(self.dir, "shared.db"), timeout=0)
            self.addCleanup(other.close)
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                other.execute("BEGIN IMMEDIATE")

    def test_which_team(self):
        del os.environ["ENG_DIR"]
        repo, tree, here = os.path.join(self.dir, "repo"), os.path.join(self.dir, "tree"), os.getcwd()
        self.addCleanup(os.chdir, here)
        git = lambda *a: subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com", "-c", "core.hooksPath=/dev/null", *a], check=True, capture_output=True)
        git("init", repo); git("-C", repo, "commit", "--allow-empty", "-m", "x"); git("-C", repo, "worktree", "add", tree); os.mkdir(os.path.join(repo, "sub"))
        want = os.path.join(os.path.realpath(repo), ".temp", "eng-mgr")
        for place in (repo, os.path.join(repo, "sub"), tree):
            os.chdir(place); self.assertEqual(eng.folder(), want)
        self.no("no team: .*team.json is missing", eng.next_task, "ada")
        self.assertFalse(os.path.exists(os.path.join(repo, ".temp")))
        os.chdir(self.dir); self.no("no git repo", eng.next_task, "ada")

    def test_config_from_stdin(self):
        with open(os.path.join(ROOT, "team.example.json")) as f:
            text = f.read()
        run = lambda *a, text="": subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), *a, "--dir", os.path.join(self.dir, "new")], input=text, capture_output=True, text=True)
        self.assertIn("aem init", run("config", "-", text=text).stderr)
        self.assertIn("aem config", run("init").stdout)
        self.assertEqual(run("config", "-", text=text).stdout, "example: 4 members, 4 machines\n")
        self.assertEqual(json.loads(run("config").stdout), json.loads(text))


class Race(Case):
    def test_two_at_once(self):
        """Two real processes act in the same moment: one task for two, then two reports with two tasks left."""
        code = ("import sys, time; sys.path.insert(0, sys.argv[1]); import eng\n"
                "for l in sys.stdin:\n at, *a = l.rstrip('\\n').split('\\t'); time.sleep(max(0, float(at) - time.time()))\n"
                " print((eng.report(a[1], int(a[2]), 'DONE', 'x', a[3]) if a[0] == 'report' else eng.next_task(a[1])).replace('\\n', ' '), flush=True)")
        who = ("ada", "ben")
        two = [subprocess.Popen([sys.executable, "-c", code, os.path.join(ROOT, "eng")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for _ in who]
        self.addCleanup(lambda: [(p.stdin.close(), p.stdout.close(), p.wait(10)) for p in two])

        def both(*cmds):
            at = time.time() + 0.003
            for p, c in zip(two, cmds):
                p.stdin.write("\t".join(map(str, (at, *c))) + "\n"); p.stdin.flush()
            out = [p.stdout.readline() for p in two]
            return [int(m[1]) if (m := re.search(r"YOUR TASK Task (\d+)", o)) else None for o in out]

        rounds, firsts = int(os.environ.get("ROUNDS", 200)), {0: 0, 1: 0}
        for i in range(rounds):
            one = self.add(machines=["bench"])
            got = both(*(("next", w) for w in who))
            self.assertEqual(sorted(got, key=str), [one, None], i)
            winner = got.index(one); firsts[winner] += 1
            other = self.add(); self.gets(who[1 - winner], other)
            mine = {winner: one, 1 - winner: other}
            left = [self.add(), self.add()]
            got = both(*(("report", w, mine[n], self.file) for n, w in enumerate(who)))
            self.assertEqual(sorted(got), left, i)
            for n, w in enumerate(who):
                self.assertEqual(self.task(got[n])["member"], w)
                self.edit(got[n], state="WAITS"); self.edit(got[n], state="DROPPED")
            self.assertEqual(self.used(), {})
        with eng.data() as db:
            self.assertEqual(eng.col(db, "SELECT count(*) FROM report"), [2 * rounds])
            self.assertEqual(eng.col(db, "SELECT count(*) FROM task WHERE state = 'DONE'"), [2 * rounds])
        self.assertGreater(min(firsts.values()), 0, "they never raced")


if __name__ == "__main__":
    unittest.main()
