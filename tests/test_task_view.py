"""Tasks summaries and selections across task completion and refresh."""
import re
import time

from test_eng import Case, eng
import dash


class TaskSummary(Case):
    def fixture(self, count, finished):
        now = time.time()
        template = dict(self.task(self.add("Sample task")), why="")
        s = dash.snapshot()
        groups = {"running": {"state": "RUNNING", "member": "ada"}, "ready": {"state": "READY"},
                  "after": {"why": "depends on task 1"}, "red": {"state": "RED", "member": "ben"},
                  "held": {"hold": "sample hold"}}
        tasks, done = [], []
        for group, extra in groups.items():
            for i in range(count):
                tasks.append(dict(template, id=len(tasks) + 1, title=f"open-{group}-{i:02}", **extra))
        for i in range(finished):
            done.append(dict(template, id=len(tasks) + i + 1, title=f"finished-{i:02}", state="DONE"))
        return dict(s, tasks=tasks, done=done), now

    def draw(self, s, now, layout, width, height):
        nav = dash.Navigation()
        nav.layout = layout
        view = dash.plain(dash.picture(s, width, height, now, nav))
        return view, re.findall(r"#[0-9]+ +P[0-9] (?:depends on task 1 · )?((?:open-[a-z]+|finished)-[0-9]+)", view)

    def test_one_hundred_tasks_keep_all_open_groups_visible(self):
        s, now = self.fixture(12, 40)
        self.assertEqual(len(s["tasks"]) + len(s["done"]), 100)
        for layout in ("A", "C"):
            for width, height in ((90, 26), (180, 38)):
                with self.subTest(layout=layout, size=(width, height)):
                    view, tasks = self.draw(s, now, layout, width, height)
                    self.assertFalse("finished-" in view, "finished rows displaced open rows")
                    shown = [sum(t.startswith(f"open-{group}-") for t in tasks)
                             for group in ("running", "ready", "after", "red", "held")]
                    self.assertGreater(min(shown), 0, shown)
                    self.assertLessEqual(max(shown) - min(shown), 1, shown)

    def test_history_uses_spare_rows_after_every_open_group(self):
        s, now = self.fixture(1, 10)
        for layout in ("A", "C"):
            with self.subTest(layout=layout):
                view, tasks = self.draw(s, now, layout, 180, 42)
                self.assertEqual(tasks[:5], [f"open-{group}-00" for group in ("running", "ready", "after", "red", "held")])
                self.assertEqual(tasks[5:], [f"finished-{i:02}" for i in range(10)])
                self.assertIn("✅ 10 done today", view)


class TaskFocus(Case):
    def setUp(self):
        super().setUp()
        self.screen = dash.Screen(False)

    def draw(self, keys=b"", refresh=False):
        self.screen.keys(keys)
        if refresh:
            self.screen.read = 0
        return dash.plain(self.screen.lines(180, 38))

    def test_completion_keeps_focus_on_open_work_and_leaves_popup_intact(self):
        selected = self.add("Selected task", done_when="Selected detail")
        remaining = self.add("Remaining task")
        self.gets("ada", selected)
        self.draw()
        self.assertIn("Selected detail", self.draw(b"Lb "))
        self.done("ada", selected)
        self.assertIn("Selected detail", self.draw(refresh=True))
        self.assertEqual(self.screen.nav.selected["Tasks"], remaining)
        self.assertIn("Remaining task", self.draw(b"\x1b"))
        self.assertIn("Selected detail", self.draw(b"\x1b[F "))
        self.assertEqual(self.screen.nav.selected["Tasks"], selected)

    def test_manual_history_selection_survives_open_insertions(self):
        finished = self.add("Finished sample", done_when="History detail")
        self.gets("ada", finished)
        self.done("ada", finished)
        self.add("Open sample")
        self.draw()
        self.draw(b"b\x1b[F")
        self.assertEqual(self.screen.nav.selected["Tasks"], finished)
        self.add("Inserted sample", priority=1)
        self.draw(refresh=True)
        self.assertEqual(self.screen.nav.selected["Tasks"], finished)
        self.assertIn("History detail", self.draw(b" "))

    def test_last_open_task_can_stay_selected_in_today_history(self):
        previous = self.add("Yesterday's task")
        self.gets("ada", previous)
        self.done("ada", previous)
        with eng.data() as db:
            db.execute("UPDATE task SET changed = ? WHERE id = ?", (time.time() - 2 * 86400, previous))
        selected = self.add("Last open task")
        self.gets("ada", selected)
        self.draw(b"b")
        self.done("ada", selected)
        picture = self.draw(refresh=True)
        self.assertEqual(self.screen.nav.selected["Tasks"], selected)
        self.assertIn("✅ 1 done today", picture)
        self.assertNotIn("Yesterday's task", picture)
