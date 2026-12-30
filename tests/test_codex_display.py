"""Synthetic member states for the dashboard's Codex display."""
import unittest

import dash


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
