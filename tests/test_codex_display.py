"""Synthetic member states for the dashboard's Codex display."""
import unittest
import os
import subprocess
import sys
import time

from test_eng import Case, ROOT, eng
import dash
import loop


def row(state, width=140):
    data = {"names": {"m": "member"}, "members": {"m": []}, "states": {"m": state},
            "plain": {"m": "free"}, "out": {}, "context": {}, "tasks": [], "leads": {},
            "lead_wake": {}}
    return dash.members_part(data, 100, width)[4][0]


class CodexDisplay(unittest.TestCase):
    def test_codex_identity_model_and_context(self):
        selected = row({"agent": "codex", "model": "gpt-1-sample", "context_left": 7, "used": 0})
        text = "".join(t for t, _ in selected)
        details = "\n".join(selected.details)
        self.assertIn("gpt-1-sample", text)
        self.assertIn("Codex", details)
        self.assertIn("gpt-1-sample", details)
        self.assertIn("Context remaining   7%", details)
        self.assertNotIn("Quota", details)
        self.assertNotIn("0k", text)
        self.assertNotIn("0 tokens", details)

    def test_unknown_and_zero_percent(self):
        unknown = row({"agent": "codex", "model": "gpt-1-sample"}, 80)
        self.assertNotIn("remaining", " ".join(unknown.details))
        self.assertNotIn("0k", "".join(t for t, _ in unknown))
        empty = row({"agent": "codex", "context_left": 0, "used": 4200})
        self.assertIn("Context remaining   0%", empty.details)
        self.assertIn("Context   4,200 tokens", empty.details)

    def test_other_agents_keep_usage_and_quota(self):
        selected = row({"model": "claude-sample", "used": 0, "quota": 7})
        self.assertIn("🧠   0k", "".join(t for t, _ in selected))
        self.assertIn("Context   0 tokens", selected.details)
        self.assertIn("Quota   7%", selected.details)
        self.assertNotIn("Codex", " ".join(selected.details))

    def test_codex_brain_column_in_compact_and_wide_views(self):
        for width in (80, 140):
            for left in (0, 7, 100, None):
                with self.subTest(width=width, left=left):
                    state = {"agent": "codex", "model": "gpt-1-sample", "used": 4200, "quota": 90}
                    if left is not None:
                        state["context_left"] = left
                    selected = row(state, width)
                    lines = dash.panel(("", "Members", "blue", "", [selected]), 1, width, 2, False)
                    text = "".join(t for t, _ in lines[1])
                    self.assertIn(f"{left}% left" if left is not None else "🧠   -", text)
                    self.assertNotIn("🧠   4k", text)
                    self.assertIn("🔋 90%", text)
                    self.assertIn("Context   4,200 tokens", selected.details)
                    if width >= 100:
                        self.assertIn("gpt-1-sample", text)


class CodexStatus(Case):
    def test_cli_reports_context_remaining_and_unknown(self):
        for left in (0, 42, None):
            with self.subTest(left=left):
                state = {"agent": "codex", "state": "idle", "since": time.time(), "used": 4200}
                if left is not None:
                    state["context_left"] = left
                with eng.data() as db:
                    loop.value(db, "states", {"ada": state, "ben": {"state": "idle", "since": time.time(), "used": 4000}})
                result = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "status", "--dir", self.team],
                                        capture_output=True, text=True, timeout=10, check=True)
                member = next(line for line in result.stdout.splitlines() if line.lstrip().startswith("ada "))
                if left is None:
                    self.assertRegex(member, r"idle\s+-\s+-\s*$")
                else:
                    self.assertIn(f"{left}% left", member)
                self.assertNotIn("4k", member)
                other = next(line for line in result.stdout.splitlines() if line.lstrip().startswith("ben "))
                self.assertIn("4k", other)
