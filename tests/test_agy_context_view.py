"""Measured agy context in both snapshots, without a live pane."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_eng
import dash
import loop
from store import state
from views import status
from views.cells import cells


def snapshot(**metrics):
    seen = dict(agent="agy", state="idle", model="Sample", effort="high", quota=7.25, **metrics)
    return dict(names={"m": "worker"}, members={"m": []}, states={"m": seen}, plain={"m": "free"},
                out={}, context={}, tasks=[], leads={},
                lead_wake=dict(blocked=False, unanswered=False, count=1, tries=0, last_at=None, lead_gone=False))


class ContextView(unittest.TestCase):
    def test_cli_member_state_has_at_least_one_space_before_context(self):
        for agent, context in (("agy", "82% left  agy  Sample  high  quota 7.25%"), ("codex", "82% left")):
            for name, label in (("idle", "idle    "), ("waiting", "waiting "),
                                ("inactive", "inactive "), ("unreadable", "unreadable ")):
                with self.subTest(agent=agent, state=name):
                    data = snapshot(context_left=82)
                    data["states"]["m"].update(agent=agent, state=name)
                    self.assertEqual(status.members(data, {}, None)[0], f"  {'worker':<18}{label}{context}  -")

    def test_remaining_and_window_survive_storage_and_reach_both_views(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        state.create(db)
        for left in (0, 82, 100):
            with self.subTest(left=left):
                data = snapshot(context_left=left, context_window_size=128000, used=4200)
                state.value(db, "states", data["states"])
                extra = db.execute("SELECT extra FROM member_runtime").fetchone()[0]
                self.assertEqual(json.loads(extra or "{}").get("context_window_size"), 128000)
                data["states"] = state.read(db, "states")
                row = dash.members_part(data, 100, 80)[4][0]
                self.assertIn(f"🧠{left}% left", dash.plain([row]))
                self.assertIn("🔋  7%", dash.plain([row]))
                for detail in (f"Context remaining   {left}%", "Context window   128,000 tokens",
                               "Sample", "Effort   high", "Quota   7.25%"):
                    self.assertIn(detail, row.details)
                line = status.members(data, {}, None)[0]
                for text in (f"{left}% left", "128,000 tokens", "agy", "Sample", "high", "quota 7.25%"):
                    self.assertIn(text, line)

    def test_partial_readings_do_not_imply_usage(self):
        for used, brain in ((0, "   -"), (4200, "   4k")):
            data = snapshot(used=used, context_window_size=128000)
            row = dash.members_part(data, 100, 80)[4][0]
            self.assertIn("🧠" + brain, dash.plain([row]))
            self.assertIn("Context window   128,000 tokens", row.details)
            self.assertNotIn("remaining", " ".join(row.details))
            line = status.members(data, {}, None)[0]
            self.assertNotIn("% left", line)
            self.assertEqual("4k" in line, bool(used))
        data = snapshot(context_left=82)
        row = dash.members_part(data, 100, 80)[4][0]
        self.assertIn("🧠82% left", dash.plain([row]))
        self.assertNotIn("tokens", " ".join(row.details))
        self.assertIn("82% left", status.members(data, {}, None)[0])

    def test_invalid_metrics_keep_their_fallbacks(self):
        for agent, left, size, metric in (("agy", -1, 0, "   4k"), ("agy", 101, -1, "   4k"),
                                         ("agy", True, "large", "   4k"), ("claude", True, 1.5, "   4k"),
                                         ("claude", None, None, "   4k"), ("codex", 82, 0, "82% left")):
            with self.subTest(agent=agent, left=left):
                data = snapshot(context_left=left, context_window_size=size, used=4200)
                data["states"]["m"]["agent"] = agent
                row = dash.members_part(data, 100, 80)[4][0]
                self.assertIn("🧠" + metric, dash.plain([row]))
                self.assertNotIn("Context window", " ".join(row.details))
                line = status.members(data, {}, None)[0]
                self.assertIn(metric, line)
                self.assertNotIn("context window", line)

    def test_pinned_lead_reaches_status_and_aligns_with_member(self):
        data = snapshot(context_left=100)
        data["leads"] = {"lead": "%4"}
        cfg = dict(meta=dict(lead_panes=data["leads"], lead_agents={"lead": "agy"}))
        server = ["5", "20"]
        reading = dict(state="busy", context_left=0, context_window_size=64000, quota=80, model="Example", effort="low")
        with patch("window.tmux", return_value="5 20 %4 0"), patch("loop.agy_state", return_value=reading):
            observed = loop.read_lead_context(cfg, server)
            data["lead_context"] = loop.visible_lead_context(cfg, server, observed)
            line = status.members(data, {}, None)[0]
            self.assertIn("0% context left", line)
            for part in ("64,000 tokens", "Example", "low", "quota 80%"):
                self.assertIn(part, line)
            data["lead_context"] = loop.visible_lead_context(cfg, server, observed, detailed=True)
        for width in (72, 80, 140):
            panel = dash.members_part(data, 100, width)
            lines = dash.plain(dash.panel(panel, 2, width, 3, False)).splitlines()[1:3]
            self.assertIn("🧠0% left", lines[0])
            self.assertIn("Context window   64,000 tokens", panel[4][0].details)
            self.assertIn("🧠100% left", lines[1])
            for icon in ("🧠", "🔋"):
                self.assertEqual(len({cells(line[:line.index(icon)]) for line in lines}), 1)
