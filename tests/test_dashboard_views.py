"""Size, dependency, and compatibility guards for dashboard rendering."""
import ast
from pathlib import Path
from unittest.mock import patch

from test_eng import Case
import dash
from views import dashboard_layout, dashboard_parts


def selected_row(frame):
    _, selected = [text for row in frame for text, colour in row if colour == "focus"]
    return selected


class DashboardViews(Case):
    def test_dashboard_names_aem_and_preserves_monitor_text(self):
        data = dash.snapshot()
        data["untils"] = {"1": dict(id=1, task=1, member="m1", at=10, by=100, file="eng.log",
                                    matches=["eng next"], pos=0)}
        self.assertIn("🤖 AEM", dash.plain([dash.header(data, 20, 80)]))
        monitor = dash.timers_part(data, 20)[4][0]
        self.assertIn("On match or timeout   aem next", monitor.details)
        self.assertIn("Match   eng next", monitor.details)

    def test_codex_effort_beside_model_and_in_space_details(self):
        data = dash.snapshot()
        seen = dict(agent="codex", state="idle", model="gpt-0.1-sample", context_left=0, quota=70)
        data["lead_context"] = {"lead": dict(seen, effort="xhigh")}
        data["states"]["ada"] = dict(seen, effort="low")
        data["lead_wake"]["count"] = 2
        with patch("dash.snapshot", return_value=data), patch("dash.member_window", return_value=None):
            for width in (40, 80, 140):
                with self.subTest(width=width):
                    screen = dash.Screen(False)
                    screen.keys(b"LL")
                    for key, level in ((("lead", "lead"), "xhigh"), ("ada", "low")):
                        line = selected_row(screen.lines(width, 24))
                        if width >= 80:
                            self.assertIn(f"gpt-0.1-sample ({level}) ", line)
                            self.assertIn("🔋 70%", line)
                        self.assertIn("🧠0% left", line)
                        if key != "ada":
                            self.assertIn("2 unread", line)
                        screen.keys(b" ")
                        self.assertEqual(screen.nav.popup.key, key)
                        self.assertIn(f"gpt-0.1-sample ({level})", dash.plain(screen.lines(width, 24)))
                        screen.keys(b"\x1b\x1b[B")

    def test_lead_and_member_share_metrics_and_leave_room_for_delivery_status(self):
        data = dash.snapshot()
        data["leads"] = {"backup": "%89"}
        data["lead_wake"].update(count=3, blocked=True, blocked_why="open dialog")
        for agent, icon in (("agy", "✨"), ("claude", "🔶"), ("codex", "🌀")):
            seen = dict(agent=agent, model="sample" + "x" * 100, state="busy", quota=2, since=40)
            if agent == "codex":
                seen["context_left"] = 100
                seen["effort"] = "medium"
            else:
                seen["used"] = 4200
            data["lead_context"] = {"backup": seen}
            data["states"]["ada"] = seen
            data["plain"]["ada"] = "works"
            data["activity_since"]["ada"] = 40
            for width in (40, 59, 80, 110):
                with self.subTest(agent=agent, width=width):
                    nav = dash.Navigation()
                    nav.layout = "A"
                    panel = dash.members_part(data, 100, width)
                    nav.bind([panel])
                    lead, member = panel[4][:2]
                    for row in (lead, member):
                        self.assertEqual(row[0], (icon + " ", ""))
                        self.assertIn(("🟢 ", ""), row)
                        self.assertEqual(("working ", "green") in row, width >= 60)
                        self.assertIn("Status   working", row.details)
                    self.assertIn(("blocked", "red"), lead)
                    metrics = lambda row: [(t, c) for t, c in row if t.startswith(("🧠", "🆘", "🟢", "working"))]
                    self.assertCountEqual(metrics(lead), metrics(member))
                    line = dash.plain(dash.panel(panel, 2, width, 3, False, nav)).splitlines()[1]
                    label = "backup 🧭" if width == 40 else "backup (lead) 🧭"
                    self.assertEqual(lead.title, "Lead · backup")
                    self.assertTrue(line.startswith(f"{icon} {label} "), line)
                    for part in ("3 unread", "🟢 working" if width >= 60 else "🟢", "🧠100% left" if agent == "codex" else "🧠   4k"):
                        self.assertIn(part, line)
                    if width >= 80:
                        self.assertIn("🆘  2%", line)
                        self.assertIn("blocked", line)
                    if agent == "codex" and width == 110:
                        self.assertIn("… (medium) ", line)
                    self.assertNotIn("%89", line)
                    self.assertIn(seen["model"] + (" (medium)" if agent == "codex" else ""), lead.details)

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
