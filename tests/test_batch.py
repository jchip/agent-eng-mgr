"""`aem add --batch`: every task of the file, or none."""
import contextlib
import io
import json
import os
import subprocess
import sys

from test_eng import Case, eng
import loop
from store import chains, tasks


class Batch(Case):
    def run_batch(self, tasks, *extra, who="lead"):
        path = os.path.join(self.dir, "batch.json")
        with open(path, "w") as f:
            f.write(tasks if isinstance(tasks, str) else json.dumps(tasks))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                eng.main(["add", "--batch", path, "--from", who, *extra])
            except SystemExit as stop:
                return False, f"{stop}\n{err.getvalue()}"
        return True, out.getvalue() + err.getvalue()

    def tables(self):
        with eng.data() as db:
            return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t}")]
                    for t in ("task", "task_after", "task_looks_at", "task_machine", "task_who", "log", "task_chain")}

    def refuses(self, why, tasks, *extra, **k):
        before = self.tables()
        ok, out = self.run_batch(tasks, *extra, **k)
        self.assertFalse(ok, out)
        self.assertRegex(out, why)
        self.assertEqual(self.tables(), before)

    def spec(self, name, **more):
        return {"name": name, "title": f"do {name}", "kind": "read", **more}

    def test_names_become_numbers_and_the_audit_is_the_usual_one(self):
        old = self.add()
        who = next(iter(eng.team()["members"]))
        ok, out = self.run_batch([
            self.spec("last", after=["first", old], continues="first", priority=3, only=[who]),
            self.spec("first", **{"needs-look": True, "done-when": "-v passes", "title": "--odd"}),
            self.spec("review", **{"look-at": ["first"], "seniority": "senior"}),
        ])
        self.assertTrue(ok, out)
        self.assertIn("added 3 tasks", out)
        self.assertIn("WARNING: --only", out)
        ids = {name: int(no) for name, no in (line.split(" = task ") for line in out.splitlines() if " = task " in line)}
        self.assertEqual(list(ids), ["last", "first", "review"])
        first, last = self.task(ids["first"]), self.task(ids["last"])
        self.assertEqual((first["title"], first["done_when"], first["needs_look"]), ("--odd", "-v passes", 1))
        self.assertEqual((last["continues"], last["priority"], first["priority"]), (ids["first"], 3, 2))
        got = self.tables()
        self.assertEqual(sorted(got["task_after"]), sorted([(ids["last"], ids["first"]), (ids["last"], old)]))
        self.assertEqual(got["task_looks_at"], [(ids["review"], ids["first"])])
        self.assertEqual([row[2:] for row in got["log"][-3:]],
                         [("lead", ids[n], "added") for n in ("first", "last", "review")])

    def test_one_task_as_the_single_command_would_make_it(self):
        single = self.task(self.add("do x"))
        ok, out = self.run_batch([self.spec("x")])
        self.assertTrue(ok, out)
        batch = self.task(int(out.split(" = task ")[1]))
        for row in (single, batch):
            del row["id"], row["changed"]
        self.assertEqual(batch, single)

    def test_references(self):
        for why, tasks in (
                ("two tasks are called a", [self.spec("a"), self.spec("a")]),
                ("a refers to b, which is not in the batch", [self.spec("a", after=["b"])]),
                ("a refers to itself", [self.spec("a", after=["a"])]),
                ("a refers to itself", [self.spec("a", continues="a")]),
                ("a circle: a, b", [self.spec("a", after=["b"]), self.spec("b", **{"look-at": ["a"]})]),
                ("b: there is no task 99", [self.spec("a"), self.spec("b", after=[99])]),
                ("b: there is no task 99", [self.spec("a"), self.spec("b", continues=99)]),
                ("a refers to b, which is not in the batch", [self.spec("a", then="b")]),
                ("a refers to itself", [self.spec("a", then="a")]),
                ("a circle: a, b", [self.spec("a", then="b"), self.spec("b", then="a")]),
                ("a circle: a, b", [self.spec("a", then="b", after=["b"]), self.spec("b")]),
                ("a circle: a, b, c", [self.spec("a", then="b"), self.spec("b", then="c"), self.spec("c", then="a")]),
                ("b: there is no task 99", [self.spec("a"), self.spec("b", then=99)])):
            with self.subTest(why=why):
                self.refuses(why, tasks)

    def test_a_number_is_never_a_guess_at_a_task_of_the_batch(self):
        new = self.add() + 1
        for key, value in (("after", [new]), ("look-at", [new]), ("continues", new), ("then", new), ("before", new)):
            with self.subTest(key=key):
                self.refuses(f"b: there is no task {new}", [self.spec("a"), self.spec("b", **{key: value})])

    def test_a_follow_up_is_checked_before_anything_stays(self):
        old = self.add()
        for why, tasks_ in (
                ("a: the follow-up would wait for itself", [self.spec("a", then=old, after=[old])]),
                ("a: --then needs an unstarted READY task", [self.spec("a", then="b"), self.spec("b", hold="later")]),
                ("a: .*adding work that needs a look", [self.spec("a", then="b", kind="look"), self.spec("b")]),
                ("a: .*adding work that needs a look", [self.spec("a", then="b", **{"needs-look": False}), self.spec("b")]),
                ("b: an automatic review", [self.spec("a", then="c"), self.spec("b", **{"look-at": ["a"]}), self.spec("c")]),
                ("a: then is a name or task number", [self.spec("a", then=["b"]), self.spec("b")]),
                ("a: with-look is a string", [self.spec("a", **{"with-look": True})]),
                ("a: --look-rounds must be", [self.spec("a", **{"with-look": "", "look-rounds": 0})]),
                ("a: --look-rounds and --branch require", [self.spec("a", **{"look-rounds": 2})])):
            with self.subTest(why=why):
                self.refuses(why, tasks_)

    def test_a_chain_of_the_batch_waits_for_each_go_and_stops_at_the_limit(self):
        old = self.add(only=["dora"])
        ok, out = self.run_batch([
            self.spec("last", after=["next"], only=["cleo"], continues="next"),     # says again what then says
            self.spec("work", then="next", only=["ada"], branch="fix", **{
                "with-look": "Check {task} on {branch}: {line}", "look-rounds": 2, "look-by": ["ben"]}),
            self.spec("next", then="last", only=["dora"], **{"look-by": ["ben"]}),
            self.spec("other", then=old, only=["cleo"]),
        ])
        self.assertTrue(ok, out)
        ids = {name: int(no) for name, no in (line.split(" = task ") for line in out.splitlines() if " = task " in line)}
        self.assertEqual(list(ids), ["last", "work", "next", "other"])
        work, following, last = ids["work"], ids["next"], ids["last"]
        with eng.data() as db:
            self.assertEqual([chains.source(db, ids[n])["follow"] for n in ("work", "next", "other")], [following, last, old])
            self.assertEqual(tasks.prerequisites(db, last), [following])
        self.refused("dora", old, f"depends on task {ids['other']}")
        for no in (old, ids["other"]):
            self.edit(no, state="DROPPED")

        def look(no, state, line="checked"):
            self.gets("ben", no)
            self.done("ben", no, state, line)

        def notices():
            with eng.data() as db:
                return [(n["mark"], n["task"]) for n in loop.of_reports(db, eng.team())]
        self.refused("dora", following, f"depends on task {work}")
        for state in ("NOGO", "NOGO"):
            self.gets("ada", work)
            self.done("ada", work, line="first pass")
            self.assertEqual(self.task(review := following + 3)["done_when"], f"Check {work} on fix: first pass")
            self.assertEqual(notices(), [])
            look(review, state, "missing check")
            self.no(f"depends on task {work}", eng.next_task, "dora", following)
        self.assertEqual((self.task(work)["state"], notices()), ("WAITS", [("NOW", review)]))
        self.edit(work, state="READY")
        self.gets("ada", work)
        self.done("ada", work)
        look(review, "GO")
        self.gets("dora", following)
        self.done("dora", following)
        self.no("depends", eng.next_task, "cleo", last)
        look(review + 1, "GO")
        self.assertEqual(notices(), [("NOW", review)])       # still only the limit
        self.gets("cleo", last)
        self.done("cleo", last)
        self.assertEqual(notices(), [("NOW", review), ("NOW", last)])

    def test_a_bad_last_task_leaves_none(self):
        good = self.spec("good", **{"needs-look": True})
        for why, bad in (
                ("bad: unknown kind", {"kind": "nope"}), ("bad: .*invalid choice", {"priority": 9}),
                ("bad: unknown member", {"only": ["nobody"]}), ("bad: unknown machine", {"machines": ["nothing"]}),
                ("bad: unknown level", {"level": "nope"}), ("bad: --minutes", {"minutes": 0}),
                ("bad: the title is empty", {"title": " "}), ("bad: unknown field: nope", {"nope": 1}),
                ("bad: unknown field: from", {"from": "lead"}), ("bad: priority is a whole number", {"priority": "1"}),
                ("bad: priority is a whole number", {"priority": True}),
                ("bad: needs-look is true or false", {"needs-look": "yes"}),
                ("bad: only is an array", {"only": "x"}), ("bad: only is an array", {"only": ["a,b"]}),
                ("bad: hold is a string", {"hold": 1}), ("bad: after is an array", {"after": "good"}),
                ("bad: after is an array", {"after": [True]}), ("bad: continues is a name", {"continues": ["good"]}),
                ("bad: .*required: --kind", {"kind": None}), ("bad: needs a title", {"title": 1})):
            with self.subTest(why=why):
                task = {k: v for k, v in {**self.spec("bad"), **bad}.items() if v is not None}
                self.refuses(why, [good, task])
        # Found only while writing, after the first task is already in the transaction.
        who = next(iter(eng.team()["members"]))
        self.refuses("bad: nobody can look", [good, self.spec("bad", only=[who], **{"look-by": [who]})])

    def test_malformed_files(self):
        for why, text in (("not JSON", "[{"), ("JSON array", "{}"), ("JSON array", "[]"), ("JSON array", "[1]"),
                          ("a field is there twice: kind", '[{"name":"a","kind":"read","kind":"code","title":"t"}]'),
                          ("task 1 of the file: needs a name", '[{"title":"t","kind":"read"}]'),
                          ("needs a name", '[{"name":"12","title":"t","kind":"read"}]')):
            with self.subTest(text=text):
                self.refuses(why, text)

    def test_only_the_lead_and_no_other_flags(self):
        tasks = [self.spec("a")]
        member = next(iter(eng.team()["members"]))
        self.refuses("only the lead|lead", tasks, who=member)
        for extra in (["--kind", "read"], ["a title"], ["--needs-look"]):
            with self.subTest(extra=extra):
                self.refuses("--batch takes only --from and --dir", tasks, *extra)

    def test_stdin_and_a_title_that_looks_like_the_flag(self):
        program = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "eng", "eng.py")
        done = subprocess.run([sys.executable, "-B", program, "add", "--batch=-", "--from", "lead"],
                              input=json.dumps([self.spec("a")]), capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("a = task ", done.stdout)
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main(["add", "--kind", "read", "--from", "lead", "--", "--batch"])
        with eng.data() as db:
            self.assertEqual(db.execute("SELECT title FROM task ORDER BY id DESC").fetchone()[0], "--batch")
