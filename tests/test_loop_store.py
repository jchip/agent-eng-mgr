"""Store boundaries and behavior for the loop's extracted queries."""
import ast
from pathlib import Path
import re
from unittest import mock

from test_eng import Case, ROOT, eng
import loop
from store import loop_activity, loop_notices, loop_tasks


class LoopStore(Case):
    def test_loop_has_no_raw_sql_or_database_execution_calls(self):
        source = Path(ROOT, "eng", "loop.py")
        tree = ast.parse(source.read_text())
        sql = re.compile(
            r"^\s*(?:SELECT\s|INSERT\s+(?:OR\s+\w+\s+)?INTO\s|REPLACE\s+INTO\s|UPDATE\s+\w+\s+SET\s|DELETE\s+FROM\s"
            r"|WITH\s+(?:RECURSIVE\s+)?\w+(?:\s*\([^)]*\))?\s+AS\s*\("
            r"|CREATE\s+(?:TABLE|INDEX|VIEW|TRIGGER)\s|ALTER\s+TABLE\s|DROP\s+\w+\s|PRAGMA\b"
            r"|(?:BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE)(?:\s+\w+)?\s*$)", re.I | re.M,
        )
        raw_calls = {"execute", "executemany", "executescript", "cursor", "commit", "rollback", "col"}
        found = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in raw_calls:
                found.append((node.lineno, node.func.attr))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and sql.match(node.value):
                found.append((node.lineno, node.value.strip().split()[0]))
        self.assertEqual(sorted(found), [])

    def test_notice_insert_deduplicates_and_uses_callers_transaction(self):
        item = loop.notice("ACT", "sample", "ada", None, "sample action", "", loop.NEXT)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with eng.data() as db:
                self.assertEqual(loop_notices.insert(db, 10, item), 1)
                self.assertEqual(loop_notices.insert(db, 20, item), 0)
                self.assertEqual(loop_notices.by_key(db, "sample")["at"], 10)
                raise RuntimeError("rollback")
        with eng.data() as db:
            self.assertIsNone(loop_notices.by_key(db, "sample"))

    def test_delivery_fence_commits_typed_and_told_together(self):
        item = loop.notice("ACT", "sample", "ada", None, "sample action", "", loop.NEXT)
        with self.assertRaisesRegex(RuntimeError, "after delivery fence"):
            with eng.data() as db:
                loop_notices.insert(db, 10, item)
                row = loop_notices.by_key(db, "sample")
                loop_notices.mark_typed(db, row["id"], 20)
                self.assertTrue(db.in_transaction)
                loop_notices.commit_delivery(db)
                self.assertFalse(db.in_transaction)
                raise RuntimeError("after delivery fence")
        with eng.data() as db:
            row = loop_notices.by_key(db, "sample")
            self.assertEqual((row["typed"], row["told"]), (20, 20))

    def test_reminder_history_matches_null_task_and_skips_next(self):
        with eng.data() as db:
            for key, task, at in (("answer earlier", None, 10), ("next initial", None, 20), ("answer other", 7, 30)):
                item = loop.notice("ACT", key, "ada", task, "sample action", "", loop.NEXT)
                loop_notices.insert(db, at, item)
                loop_notices.mark_typed(db, loop_notices.by_key(db, key)["id"], at)
            self.assertEqual(loop_notices.last_task_delivery(db, "ada", loop.NEXT, None, 0, skip_next=False), 20)
            self.assertEqual(loop_notices.last_task_delivery(db, "ada", loop.NEXT, None, 0, skip_next=True), 10)
            self.assertIsNone(loop_notices.last_task_delivery(db, "ada", loop.NEXT, None, 10, skip_next=True))

    def test_report_duplicate_stops_at_a_new_task_start(self):
        task = self.add("Sample work")
        report_text = "sample 'quoted' text"
        with eng.data() as db:
            with mock.patch("time.time", return_value=100):
                prior = eng.store(db, task, "RED", "ada", report_text, self.file)
            with mock.patch("time.time", return_value=110):
                again = eng.store(db, task, "RED", "ada", report_text, self.file)
            report = {"id": again, "task": task, "state": "RED", "member": "ada", "line": report_text,
                      "file": self.file, "at": 110}
            self.assertEqual(loop_activity.duplicate_reports(db, report, 90), [prior])
            with mock.patch("time.time", return_value=105):
                eng.note(db, "ada", task, "started")
            self.assertEqual(loop_activity.duplicate_reports(db, report, 90), [])

    def test_review_conflicts_check_both_link_directions(self):
        work = self.add("Sample work", needs_look=True, only=["ada"], look_by=["ben"])
        self.gets("ada", work)
        self.done("ada", work)
        review = work + 1
        self.gets("ben", review)
        self.done("ben", review, "GO")
        with eng.data() as db:
            self.assertTrue(loop_tasks.is_review_conflict(db, review, "ada", reviewing=True))
            self.assertFalse(loop_tasks.is_review_conflict(db, review, "ben", reviewing=True))
            self.assertTrue(loop_tasks.is_review_conflict(db, work, "ben", reviewing=False))
            self.assertFalse(loop_tasks.is_review_conflict(db, work, "ada", reviewing=False))

    def test_timed_task_order_and_main_task_filter(self):
        late = self.add("Later")
        early = self.add("Earlier")
        main = self.add("High priority", priority=1)
        side = self.add("Side work", side=True, priority=1)
        with eng.data() as db:
            for task, deadline in ((late, 200), (early, 100), (main, 200), (side, 100)):
                eng.put(db, task, not_before=deadline)
            self.assertEqual([row["id"] for row in loop_tasks.timed_ready(db, 200)], [side, main, early, late])
            self.assertEqual([row["id"] for row in loop_tasks.timed_ready(db, 200, main_only=True)], [main, early, late])
            self.assertEqual([row["id"] for row in loop_tasks.timed_ready(db, 99)], [])
