"""Size, dependency, and compatibility guards for dashboard rendering."""
import ast
from pathlib import Path
from unittest.mock import patch

from test_eng import Case
import dash
from views import dashboard_layout, dashboard_parts


class DashboardViews(Case):
    def test_dashboard_and_renderers_stay_within_the_size_limits(self):
        for module in (dash, dashboard_layout, dashboard_parts):
            with self.subTest(module=module.__name__):
                source = Path(module.__file__).read_text()
                self.assertLessEqual(len(source.splitlines()), 350)
                for node in ast.walk(ast.parse(source)):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.assertLessEqual(node.end_lineno - node.lineno + 1, 50, node.name)

    def test_renderers_do_not_import_top_level_modules(self):
        legacy = {"eng", "loop", "dash", "lead_wake", "shuffle", "window", "type_line"}
        for module in (dashboard_layout, dashboard_parts):
            tree = ast.parse(Path(module.__file__).read_text())
            with self.subTest(module=module.__name__):
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        self.assertTrue(legacy.isdisjoint(n.name.split(".")[0] for n in node.names))
                    if isinstance(node, ast.ImportFrom) and not node.level:
                        self.assertNotIn(node.module.split(".")[0], legacy)

    def test_picture_routes_through_dashboard_mock_targets(self):
        s = dash.snapshot()
        now = 100
        with patch.object(dash, "header", wraps=dash.header) as header, \
             patch.object(dash, "lead_rows", wraps=dash.lead_rows) as leads, \
             patch.object(dash, "tasks_part", wraps=dash.tasks_part) as tasks, \
             patch.object(dash, "panel", wraps=dash.panel) as panel:
            view = dash.picture(s, 160, 38, now, dash.Navigation())
        self.assertEqual(len(view), 38)
        header.assert_called_once_with(s, now, 160)
        tasks.assert_called_once_with(s, now, 96)
        leads.assert_called_once()
        self.assertEqual([call.args[0][1] for call in panel.call_args_list],
                         ["Nothing needs the lead", "Members", "Tasks", "Timers", "Machines", "Typed", "Plugins"])
