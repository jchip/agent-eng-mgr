import ast
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from test_eng import Case, eng


class AdminBoundary(Case):
    def test_admin_facade_delegates_full_implementations(self):
        source = Path(eng.__file__).read_text()
        entries = {node.name: node for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        for name in ("take", "free_task", "answer", "change", "status", "stats"):
            if name in entries:
                function = entries[name]
                self.assertLessEqual(function.end_lineno - function.lineno + 1, 12, name)

    def test_status_keeps_observer_source_and_runtime_activity_hook(self):
        task = self.add()
        visits = []

        @contextmanager
        def observer():
            visits.append("observer")
            with patch("loop.member_status", return_value=("sample activity", 42)):
                yield db

        with eng.data() as db, patch("eng.data", side_effect=AssertionError("writer called")):
            result = eng.status(source=observer)
        self.assertEqual(visits, ["observer"])
        self.assertEqual(result["tasks"][0]["id"], task)
        self.assertEqual(result["plain"]["ada"], "sample activity")
        self.assertEqual(result["activity_since"]["ada"], 42)

    def test_change_keeps_caller_options_and_rolls_back_a_rejected_edit(self):
        task = self.add(title="before")
        options = {"title": "after", "only": ["ada"], "look_by": ["ada"]}
        self.no("nobody can look", eng.change, "lead", task, options)
        self.assertEqual(options, {"title": "after", "only": ["ada"], "look_by": ["ada"]})
        self.assertEqual(self.task(task)["title"], "before")
        with eng.data() as db:
            self.assertEqual(eng.names(db, task, "only"), [])

    def test_take_calls_current_lease_hook_for_the_running_owner(self):
        task = self.add()
        self.gets("ada", task)
        with patch("eng.hold", wraps=eng.hold) as hold:
            eng.take("ada", "bench", task, "23:45")
        self.assertEqual(hold.call_args.args[2:4], (task, ["bench"]))
        self.assertEqual(self.used(), {"bench": task})
