"""Synthetic agy observations in the dashboard and text status."""

import subprocess
import sys
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from test_codex_display import row
from test_eng import Case, ROOT, eng
import dash
import loop


MODEL = "claude-Example Model 2"


class AgyDashboard(TestCase):
    def test_exact_model_at_standard_and_wide_widths(self):
        for width in (80, 140):
            with self.subTest(width=width):
                selected = row({"agent": "agy", "model": MODEL, "effort": "high", "quota": 7}, width)
                frame = dash.panel(("", "Members", "blue", "", [selected]), 1, width, 2, False)
                member = dash.plain(frame).splitlines()[1]
                self.assertIn(MODEL, member)
                self.assertIn("🔋  7%", member)
                self.assertNotIn("0k", member)
                for detail in ("Agent   agy", MODEL, "Effort   high", "Quota   7%"):
                    self.assertIn(detail, selected.details)
                self.assertNotIn("Context   0 tokens", selected.details)

    def test_long_model_leaves_room_for_metrics_and_keeps_full_details(self):
        model = "Example " + "x" * 100
        state = {"agent": "agy", "model": model, "used": 4200, "quota": 9}
        selected = row(state, 80)
        frame = dash.panel(("", "Members", "blue", "", [selected]), 1, 80, 2, False)
        member = dash.plain(frame).splitlines()[1]
        self.assertIn("Example", member)
        self.assertIn("🧠   4k", member)
        self.assertIn("🔋  9%", member)
        self.assertIn(model, selected.details)
        self.assertIn("Context   4,200 tokens", selected.details)
        self.assertFalse(any(detail.startswith("Effort") for detail in selected.details))

    def test_agent_is_visible_when_the_footer_supplies_no_model(self):
        selected = row({"agent": "agy", "state": "unreadable", "used": 0}, 80)
        self.assertIn("Agent   agy", selected.details)
        self.assertNotIn("Context   0 tokens", selected.details)
        self.assertIn("🧠   -", "".join(text for text, _ in selected))


class AgyStatus(Case):
    def setUp(self):
        with patch("window.server", return_value=None):
            super().setUp()

    def test_cli_reports_agy_model_and_keeps_usage_and_quota_separate(self):
        for usage in ({}, {"used": 0}, {"used": 4200}):
            with self.subTest(usage=usage):
                state = {"agent": "agy", "state": "idle", "since": time.time(), "model": MODEL,
                         "effort": "high", "quota": 7.5, **usage}
                with eng.data() as db:
                    loop.value(db, "states", {"ada": state, "ben": {"state": "idle", "used": 0}})
                output = subprocess.check_output([sys.executable, str(Path(ROOT, "eng", "eng.py")),
                                                  "status", "--dir", self.team], text=True, timeout=10)
                member = next(line for line in output.splitlines() if line.lstrip().startswith("ada "))
                for word in ("agy", MODEL, "high", "quota 7.5%"):
                    self.assertIn(word, member)
                self.assertEqual("4k" in member, bool(usage.get("used")))
                self.assertNotIn("0k", member)
                other = next(line for line in output.splitlines() if line.lstrip().startswith("ben "))
                self.assertIn("0k", other)
