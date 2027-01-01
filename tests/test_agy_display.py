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
                self.assertIn(MODEL + " (high) ", member)
                self.assertIn("🔋  7%", member)
                self.assertNotIn("0k", member)
                for detail in ("Agent   agy", MODEL + " (high)", "Quota   7%"):
                    self.assertIn(detail, selected.details)
                self.assertNotIn("Context   0 tokens", selected.details)

    def rows(self, width, model="Gemini Neon", effort="high", **more):
        """The lead's and the member's row for the same session."""
        seen = {"agent": "agy", "state": "idle", "model": model, "used": 4200, "quota": 70, **more}
        if effort:
            seen["effort"] = effort
        wake = dict(blocked=False, unanswered=False, count=2, tries=0, last_at=None, lead_gone=False)
        data = dict(names={"m": "worker"}, members={"m": []}, states={"m": seen}, plain={"m": "free"}, out={}, context={},
                    tasks=[], leads={"lead": None}, lead_context={"lead": seen}, lead_wake=wake)
        panel = dash.members_part(data, 100, width)
        lines = dash.plain(dash.panel(panel, 2, width, 3, False)).splitlines()[1:3]
        return list(zip(("lead", "worker"), lines, panel[4]))

    def test_effort_stands_beside_the_model_for_lead_and_member(self):
        for width in (72, 80, 100, 140):
            for name, line, selected in self.rows(width):
                with self.subTest(width=width, name=name):
                    self.assertIn(name, line)
                    self.assertIn("Gemini Neon (high) ", line)
                    for part in ("🧠   4k", "🔋 70%", "2 unread" if name == "lead" else "free"):
                        self.assertIn(part, line)
                    for detail in ("Gemini Neon (high)", "Context   4,200 tokens"):
                        self.assertIn(detail, selected.details)
        for _, line, _ in self.rows(100, effort=None):
            self.assertIn("Gemini Neon 💤 idle", line)
        for _, line, _ in self.rows(100, model=None):
            self.assertNotIn("high", line)

    def test_effort_never_shortens_the_model_in_a_narrow_row(self):
        for width in range(40, 80):
            for (name, line, _), (_, plain, _) in zip(self.rows(width), self.rows(width, effort=None)):
                with self.subTest(width=width, name=name):
                    if "Gemini Neon (high) " not in line:
                        self.assertEqual(line, plain)

    def test_a_long_model_is_cut_before_its_effort_at_standard_width(self):
        for name, line, selected in self.rows(100, model="Example " + "x" * 100):
            with self.subTest(name=name):
                self.assertRegex(line, r"Example x+… \(high\) ")
                self.assertIn("🔋 70%", line)
                self.assertIn("Example " + "x" * 100 + " (high)", selected.details)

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
                for word in ("agy", MODEL + " (high)", "quota 7.5%"):
                    self.assertIn(word, member)
                self.assertEqual("4k" in member, bool(usage.get("used")))
                self.assertNotIn("0k", member)
                other = next(line for line in output.splitlines() if line.lstrip().startswith("ben "))
                self.assertIn("0k", other)
