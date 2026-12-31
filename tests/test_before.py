"""--before N: the lead orders tasks of one priority. It changes the order only, never who may have a task."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

from test_eng import Case, ROOT, eng
from test_ready_assignment import ReadyAssignment as LoopCase
from engine import ready_assignment
from store import assignment
import loop


class Before(Case):
    def configure(self, **members):
        cfg = eng.team()
        for who, settings in members.items():
            cfg["members"][who].update(settings)
        eng.config("lead", json.dumps(cfg))

    def order(self, who="ada"):
        with eng.data() as db:
            return [t["id"] for t in eng.picker.options(db, eng.team(), who)[0]]

    def pairs(self):
        with eng.data() as db:
            return assignment.order(db)

    def returned(self, who="ada"):
        no = self.add(only=[who])
        self.gets(who, no)
        eng.report(who, no, "QUESTION", "A or B?")
        self.edit(no, state="READY")
        self.assertEqual(self.task(no)["member"], who)
        return no

    def test_moves_directly_before_and_leaves_the_rest(self):
        a, b, c, d = (self.add() for _ in range(4))
        self.assertEqual(self.order(), [a, b, c, d])
        self.assertIn(f"edited: before {b}", self.log_of(d, before=b))
        self.assertEqual(self.order(), [a, d, b, c])
        self.assertIn(f"Before: {b}", eng.show(d))
        self.gets("ada", a)

    def log_of(self, no, **k):
        self.edit(no, **k)
        return eng.show(no)

    def test_add_goes_before_returned_work_in_next_and_after_a_report(self):
        back = self.returned()
        self.assertEqual(self.order(), [back])
        new = self.add(before=back)
        self.gets("ada", new)
        self.assertIn(f"YOUR TASK\nTask {back} ", self.done("ada", new))

    def test_goes_before_takes_first_and_harder_levels(self):
        self.configure(ada=dict(takes_first=["high"]))
        hard, easy = self.add(level="high"), self.add(level="low")
        self.assertEqual(self.order(), [hard, easy])
        self.edit(easy, before=hard)
        self.assertEqual(self.order(), [easy, hard])
        self.gets("ada", easy)

    def test_side_tasks_keep_the_order_too(self):
        main, a, b = self.add(priority=1), self.add(side=True), self.add(side=True)
        self.edit(b, before=a)
        out = eng.next_task("ada")
        self.assertIn(f"YOUR TASK\nTask {main} ", out)
        self.assertIn(f"A SIDE TASK\nTask {b} ", eng.next_task("ada"))

    def test_it_never_blocks_or_widens_eligibility(self):
        gate = self.add(only=["ben"])
        a = self.add()
        for rule in (dict(only=["ben"]), dict(never=["ada"]), dict(after=[gate]), dict(not_before="23:59", only=["ben"])):
            with self.subTest(rule=rule):
                b = self.add(before=a, **rule)
                self.assertEqual(self.order(), [a])
                self.edit(b, state="DROPPED")
        b = self.add(before=a, hold="later")
        self.assertEqual(self.order(), [a])
        self.edit(b, state="READY")
        self.assertEqual(self.order(), [b, a])

    def test_order_outlives_the_task_between(self):
        a, b, c = (self.add() for _ in range(3))
        self.edit(b, before=a)
        self.edit(c, before=b)
        self.assertEqual(self.order(), [c, b, a])
        self.edit(b, state="DROPPED")
        self.assertEqual(self.order(), [c, a])

    def test_newest_move_wins_without_a_cycle(self):
        a, b, c = (self.add() for _ in range(3))
        self.edit(b, before=a)
        self.edit(c, before=b)
        self.edit(a, before=c)
        self.assertEqual(self.order(), [a, c, b])
        self.edit(b, before=a)
        self.assertEqual(self.order(), [b, a, c])
        self.assertFalse({(y, x) for x, y in self.pairs()} & self.pairs())

    def test_a_new_priority_clears_the_order(self):
        a, b = self.add(), self.add()
        self.edit(b, before=a)
        self.edit(b, priority=2)
        self.assertEqual(self.order(), [b, a])
        self.edit(a, priority=1)
        self.assertEqual(self.order(), [a, b])
        self.edit(b, priority=1, before=a)
        self.assertEqual(self.order(), [b, a])

    def test_refused_targets_change_nothing(self):
        busy, a, other, held = self.add(), self.add(), self.add(priority=1, only=["ben"]), self.add(hold="wait")
        self.gets("ada", busy)

        def state():
            with eng.data() as db:
                return [[tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
                        for t in ("task", "task_before", "task_assignment", "log")]
        before = state()
        for why, target in (("no task 99", 99), ("is RUNNING", busy), ("is WAITS", held), ("has priority 1", other)):
            with self.subTest(why=why):
                self.no(why, self.edit, a, title="changed", before=target)
                self.no(why, self.add, before=target)
        self.no("before itself", self.edit, a, title="changed", before=a)
        self.no("is RUNNING", self.edit, busy, title="changed", before=a)
        self.no("nobody can look", self.add, before=a, only=["ben"], look_by=["ben"])
        self.no("lead", eng.change, "ada", a, dict(before=other))
        self.assertEqual(state(), before)

    def test_command_line_and_an_existing_database(self):
        a, b = self.add(), self.add()
        with closing(sqlite3.connect(Path(self.team, "eng.db"))) as db:
            db.execute("DROP TABLE task_before")        # a team from before this option
            db.commit()
        def aem(*args):
            return subprocess.run([sys.executable, "-B", os.path.join(ROOT, "eng", "eng.py"), *args],
                                  env=dict(os.environ), capture_output=True, text=True)
        self.assertEqual(self.order(), [a, b])
        out = aem("edit", str(b), "--before", str(a), "--from", "lead")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.order(), [b, a])
        out = aem("add", "urgent", "--kind", "read", "--before", str(b), "--from", "lead")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self.order(), [b + 1, b, a])
        self.assertNotEqual(aem("edit", str(b), "--before", "99", "--from", "lead").returncode, 0)
        self.assertIn("--before N", aem("--help").stdout)
        self.assertIn(f"Task {b + 1} ", aem("next", "--from", "ada").stdout)


class Match(Case):
    def test_a_shared_limit_goes_to_the_first_task(self):
        cfg = eng.team()
        low, first = self.add(), self.add()
        a, b = self.task(low), self.task(first)
        room = lambda no, taken: not taken
        choices = {"ada": [a], "ben": [b, a]}
        self.assertEqual(ready_assignment.match(cfg, choices, room)["ada"]["id"], low)
        chosen = ready_assignment.match(cfg, choices, room, {(first, low)})
        self.assertEqual({w: t["id"] for w, t in chosen.items()}, {"ben": first})


class Handout(LoopCase):
    """The loop's own choices follow the new order."""
    def one_free(self):
        self.configure()
        self.set("ada", ago=loop.REMIND + 5)

    def chosen(self):
        with eng.data() as db:
            return {w: i["task"] for w, i in (loop.value(db, ready_assignment.KEY) or {}).items()}

    def test_automatic_choice_uses_the_order(self):
        self.one_free()
        a, b = self.add(), self.add()
        self.edit(b, before=a)
        self.round()
        self.assertEqual(self.wakes(), [("ada", b)])
        self.gets("ada", b)

    def test_a_stale_choice_is_dropped(self):
        self.one_free()
        a = self.add()
        self.round()
        self.assertEqual(self.chosen(), {"ada": a})
        b = self.add(before=a)
        self.assertEqual(self.chosen(), {})
        self.gets("ada", b)

    def test_a_refused_or_held_move_keeps_the_choice(self):
        self.one_free()
        a = self.add()
        self.round()
        self.no("before itself", self.edit, a, before=a)
        self.add(before=a, hold="later")
        self.assertEqual(self.chosen(), {"ada": a})

    def test_reordering_keeps_deferred_prefer_and_timed_reservation(self):
        self.one_free()
        a = self.add()
        self.gets("ada", a)
        eng.later("ada", a, "23:59", self.file)
        at = self.task(a)["not_before"]
        with eng.data() as db:
            res = {str(a): dict(member="ada", not_before=at, at=1.0, warned_late=False)}
            loop.value(db, "reservations", res)
            loop.value(db, ready_assignment.KEY, {"ada": dict(task=a, at=1.0, wait=None)})
        self.add(before=a)
        self.assertEqual(self.chosen(), {})
        with eng.data() as db:
            self.assertEqual(loop.value(db, "deferred")[str(a)]["prefer"], "ada")
            self.assertEqual(loop.value(db, "reservations"), res)


for name in dir(LoopCase):          # the inherited tests run in their own file
    if name.startswith("test_"):
        setattr(Handout, name, None)
del LoopCase
