import ast
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import dash
import lead_wake
import loop
import shuffle


class ImportBoundaries(unittest.TestCase):
    def test_no_entry_module_imports_eng_or_loop_even_inside_functions(self):
        root = Path(eng.__file__).parent
        for name in ("dash", "lead_wake", "shuffle"):
            tree = ast.parse((root / f"{name}.py").read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    imports = [node.module or "", *(alias.name for alias in node.names if node.level)]
                else:
                    continue
                with self.subTest(module=name, line=node.lineno):
                    self.assertTrue({"eng", "loop"}.isdisjoint(dep.split(".")[0] for dep in imports))

    def test_shuffle_source_size(self):
        source = Path(shuffle.__file__).read_text()
        self.assertLessEqual(len(source.splitlines()), 350)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.FunctionDef):
                with self.subTest(function=node.name):
                    self.assertLessEqual(node.end_lineno - node.lineno + 1, 50)

    def test_header_before_startup_uses_default_cadence(self):
        program = """import dash
s = {"loop": {"beat": 100, "mode": "dry"}, "folder": "sample"}
print("".join(text for text, _ in dash.header(s, 105, 100)))
"""
        result = subprocess.run([sys.executable, "-B", "-c", program], cwd=Path(eng.__file__).parent,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("next in 10s", result.stdout)

    def test_startup_also_binds_when_loop_is_imported_first(self):
        program = """import loop, dash
s = {"loop": {"beat": 100, "mode": "dry"}, "folder": "sample"}
assert "next in 10s" in "".join(text for text, _ in dash.header(s, 105, 100))
"""
        result = subprocess.run([sys.executable, "-c", program], cwd=Path(eng.__file__).parent,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class StartupBindings(Case):
    def test_dashboard_reads_current_status_and_cadence(self):
        with patch("eng.status", wraps=eng.status) as status, patch("loop.EVERY", 20):
            snap = dash.snapshot()
            snap["loop"].update(beat=100, process={"state": "running", "pid": 1})
            heading = "".join(text for text, _ in dash.header(snap, 105, 100))
        status.assert_called_once()
        self.assertIn("next in 15s", heading)

    def test_lead_notice_read_uses_current_report_callback(self):
        with patch("loop.of_reports", return_value=[]) as reports:
            self.assertEqual(lead_wake.LeadWake.read_notices("lead"), [])
        reports.assert_called_once()

    def test_shuffle_plan_resolves_current_pane_callbacks(self):
        cfg = eng.team()
        placed = {"members": cfg["members"]}
        with patch("loop.placed", return_value=placed) as resolve, patch("loop.tops", return_value={}), \
             patch("window.seats"), patch("window.moves", return_value=([], [])) as moves:
            self.assertIn("PLAN, nothing was changed", shuffle.plan("lead", json.dumps(cfg)))
        self.assertEqual(resolve.call_count, 2)
        moves.assert_called_once_with(placed)
        self.assertEqual(eng.team(), cfg)
