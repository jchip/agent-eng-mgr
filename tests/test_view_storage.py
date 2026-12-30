"""Storage contracts for the dashboard, lead notices and team changes."""
import ast
import subprocess
import sys
import unittest

from test_arch import ROOT, SQL, imports
from test_eng import Case, eng


class ViewStorage(Case):
    def test_dashboard_history_is_filtered_and_ordered(self):
        from store import dashboard, notices

        old, early, late, look, linked = [self.add() for _ in range(5)]
        with eng.data() as db:
            db.executemany("UPDATE task SET state = 'DONE', changed = ? WHERE id = ?",
                           [(99, old), (100, early), (101, late)])
            db.execute("UPDATE task SET kind = 'look' WHERE id = ?", (look,))
            db.execute("INSERT INTO task_looks_at VALUES (?, ?)", (linked, old))
            for key, typed in (("untyped", None), ("older", 88), ("first", 99), ("second", 99)):
                self.notice(db, key, "ACT", 80, action="next", typed=typed)
            self.assertEqual([t["id"] for t in dashboard.done_since(db, 100)], [late, early])
            self.assertEqual(dashboard.look_tasks(db), {look, linked})
            self.assertEqual([n["key"] for n in notices.typed_history(db)], ["second", "first", "older"])

    def notice(self, db, key, mark, at, action=None, typed=None, told=None):
        return db.execute("INSERT INTO notice (key, mark, at, text, helper, types, typed, told) "
                          "VALUES (?, ?, ?, ?, '', ?, ?, ?)",
                          (key, mark, at, key, action, typed, told)).lastrowid

    def test_lead_inbox_filters_counts_and_marks_only_read_rows(self):
        from store import notices

        with eng.data() as db:
            immediate = self.notice(db, "now", "NOW", 110)
            self.notice(db, "recent", "LATER", 101)
            self.notice(db, "old", "LATER", 100)
            self.notice(db, "act", "ACT", 80, action="next")
            self.notice(db, "read", "NOW", 90, told=96)
            self.assertEqual(notices.waiting(db, False, 100), (2, 100))
            self.assertEqual(notices.waiting(db, True, 100), (3, 80))
            self.assertEqual([n["key"] for n in notices.unread(db, False)], ["now", "recent", "old"])
            self.assertEqual([n["key"] for n in notices.unread(db, True)], ["now", "act", "recent", "old"])
            notices.mark_read(db, [immediate, None], 130)
            self.assertEqual(notices.waiting(db, False, 100), (1, 100))
            self.assertEqual(eng.col(db, "SELECT key FROM notice WHERE told = 130"), ["now"])

    def test_shuffle_moves_rules_and_keeps_closed_member_exclusions(self):
        from store import shuffle as roster

        open_task, closed = self.add(), self.add()
        with eng.data() as db:
            db.execute("UPDATE task SET state = 'DONE' WHERE id = ?", (closed,))
            db.execute("UPDATE task SET member = 'ada'")
            for task in (open_task, closed):
                db.executemany("INSERT INTO task_who VALUES (?, ?, ?)",
                               [(task, "ada", "only"), (task, "ben", "only"), (task, "cleo", "never")])
            roster.transfer_rules(db, "ada", "ben")
            self.assertEqual(eng.col(db, "SELECT task FROM task_who WHERE who = 'ada'"), [])
            self.assertEqual(eng.col(db, "SELECT task FROM task_who WHERE who = 'ben' ORDER BY task"), [open_task, closed])
            self.assertEqual([t["id"] for t in roster.open_tasks(db, "ada")], [open_task])
            self.assertEqual(roster.remove_open_exclusions(db, "cleo"), [open_task])
            self.assertEqual(eng.col(db, "SELECT task FROM task_who WHERE who = 'cleo'"), [closed])

    def test_shuffle_aliases_follow_ids_and_only_unread_renames_are_retired(self):
        from store import notices
        from store import shuffle as roster

        with eng.data() as db:
            db.execute("INSERT INTO old_name VALUES ('alias', 'ada')")
            roster.update_old_names(db, {"ada": {"name": "first"}, "ben": {"name": "second"}},
                                    {"ada": {"name": "alias"}})
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM old_name ORDER BY name")],
                             [("first", "ada"), ("second", "ben")])
            self.notice(db, "rename-now", "ACT", 100, action="rename")
            self.notice(db, "rename-read", "ACT", 100, action="rename", told=105)
            self.notice(db, "next", "ACT", 100, action="next")
            notices.retire_action(db, "rename", 110)
            self.assertEqual(eng.col(db, "SELECT told FROM notice ORDER BY id"), [110, 105, None])


class ViewBoundaries(unittest.TestCase):
    def test_storage_is_outside_the_three_entry_modules(self):
        for name in ("dash", "lead_wake", "shuffle"):
            tree = ast.parse((ROOT / f"{name}.py").read_text())
            with self.subTest(module=name):
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        self.assertIsNone(SQL.search(node.value), node.lineno)
                for node in tree.body:
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        self.assertTrue({"eng", "loop"}.isdisjoint(imports(node)))

    def test_importing_entry_modules_does_not_load_eng_or_loop(self):
        check = "import sys, dash, lead_wake, shuffle\nassert not {'eng', 'loop'}.intersection(sys.modules)"
        result = subprocess.run([sys.executable, "-c", check], cwd=ROOT, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
