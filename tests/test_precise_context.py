"""Measured token counts of every assistant, in rows, details and status."""
import unittest
from unittest.mock import patch

from test_eng import eng  # noqa: F401  sets the path
from test_members_alignment import _col, _mixed_snapshot
import dash
import loop
from views import context, status
from views.cells import cells

COUNTS = {
    "codex": dict(context_left=68, context_used_tokens=87_654, context_window_size=272_000),
    "agy": dict(context_left=82, context_input_tokens=189_337, context_output_tokens=512, context_window_size=1_048_576),
    "claude": dict(context_left=73, context_input_tokens=136_412, context_output_tokens=2_210, context_window_size=200_000),
}
LINES = {
    "codex": ["used 87,654", "window 272,000"],
    "agy": ["input 189,337", "output 512", "window 1,048,576"],
    "claude": ["input 136,412", "output 2,210", "window 200,000"],
}
COMPACT = {"codex": "87k/272k", "agy": "189k/1M", "claude": "136k/200k"}


def filled():
    now, data = _mixed_snapshot()
    data["lead_context"]["manager"].update(COUNTS["codex"])
    data["states"]["m1"].update(COUNTS["claude"])
    data["states"]["m3"].update(COUNTS["agy"])
    return now, data


def panel(data, now, width):
    return dash.plain(dash.panel(dash.members_part(data, now, width), 6, width, 7, False)).splitlines()[1:7]


class PreciseContext(unittest.TestCase):
    def test_details_and_status_label_each_count(self):
        now, data = filled()
        rows = dash.members_part(data, now, 130)[4]
        lines = [line for line in status.members(data, {1: "1", 2: "2"}, None) if not line.startswith("      ")]
        for at, agent in ((0, "codex"), (2, "claude"), (4, "agy")):
            with self.subTest(agent=agent):
                got = [d for d in rows[at].details if d and d.startswith("Context ") and d.endswith("tokens")
                       and not d.startswith("Context   ")]
                self.assertEqual(got, [f"Context {text.replace(' ', '   ')} tokens" for text in LINES[agent]])
                self.assertIn(f"Context remaining   {COUNTS[agent]['context_left']}%", rows[at].details)
                self.assertIn("  ".join(f"context {text} tokens" for text in LINES[agent]), lines[at])
                self.assertRegex(lines[at], rf"\b{COUNTS[agent]['context_left']}% (context )?left")
        self.assertIn("Context   136,000 tokens", rows[2].details)      # the older reading stays beside them
        self.assertIn(" 136k  73% left", lines[2])

    def test_compact_counts_show_only_with_room_and_stay_aligned(self):
        now, data = filled()
        for width, shown in ((40, False), (60, False), (79, False), (80, False), (100, False), (114, True), (190, True)):
            with self.subTest(width=width):
                lines = panel(data, now, width)
                self.assertTrue(all(cells(line) <= width for line in lines), lines)
                for at, agent in ((0, "codex"), (2, "claude"), (4, "agy")):
                    self.assertIn(f"🧠{COUNTS[agent]['context_left']}% left", lines[at])
                    self.assertEqual(COMPACT[agent] in lines[at], shown, lines[at])
                if width >= 60:
                    self.assertEqual(len({_col(line, "🧠") for line in lines}), 1, lines)
                    self.assertEqual(len({_col(line, "🆘" if "🆘" in line else "🔋") for line in lines}), 1, lines)
                if shown:
                    self.assertEqual(len({_col(line, COMPACT[a]) + cells(COMPACT[a])
                                          for line, a in ((lines[0], "codex"), (lines[2], "claude"), (lines[4], "agy"))}), 1)
                    for text in ("Sample Helios", "#1 Verify ali", "2 unread"):
                        self.assertTrue(any(text in line for line in lines), lines)

    def test_a_narrow_pane_with_spare_cells_still_has_no_counts(self):
        now, data = filled()
        for seen in (*data["states"].values(), *data["lead_context"].values()):
            seen.pop("model", None)
        data["leads"], data["lead_context"] = {"lead": "%1"}, {"lead": data["lead_context"]["manager"]}
        self.assertNotIn("87k", panel(data, now, 79)[0])
        self.assertIn("87k/272k", panel(data, now, 80)[0])

    def test_rows_without_counts_are_unchanged(self):
        now, data = _mixed_snapshot()
        for width in (60, 80, 114, 190):
            lines = panel(data, now, width)
            self.assertEqual(_col(lines[0], "🔋") - _col(lines[0], "🧠"), 2 + 9 + 1)     # 100% left is the widest
        text = "\n".join(status.members(data, {1: "1", 2: "2"}, None))
        self.assertNotIn("tokens", text)

    def test_nothing_is_inferred_added_up_or_taken_from_a_bad_value(self):
        self.assertEqual(context.compact_count(dict(context_left=50, context_window_size=200_000)), "")
        self.assertEqual(context.compact_count(dict(context_output_tokens=9_000)), "")
        self.assertEqual(context.compact_count(dict(context_input_tokens=5_000, context_output_tokens=9_000)), "5k")
        self.assertEqual(context.context_counts(dict(context_used_tokens=0)), {"used": 0})
        for bad in (True, -1, 1.5, "9", None):
            self.assertEqual(context.context_counts(dict(context_used_tokens=bad, context_input_tokens=bad)), {})
        for n, text in ((0, "0"), (999, "999"), (1_000, "1k"), (999_999, "999k"), (1_000_000, "1M"), (1_500_000, "1.5M")):
            self.assertEqual(context.compact_count(dict(context_used_tokens=n)), text)

    def test_every_lead_reaches_status_and_dashboard(self):
        server = ["5", "20"]
        for agent, probe in (("codex", "loop.codex_state"), ("agy", "loop.agy_state"), ("claude", "loop.claude")):
            for state in ("idle", "shell") if agent == "claude" else ("idle",):
                with self.subTest(agent=agent, state=state):
                    cfg = dict(meta=dict(lead_panes={"lead": "%4"}, lead_agents={"lead": agent}), members={})
                    reading = dict(state=state, session="sample", model="example", effort="low", used=4200, **COUNTS[agent])
                    with patch("window.tmux", return_value="5 20 %4 0"), patch(probe, return_value=reading):
                        observed = loop.read_lead_context(cfg, server, {"pane": "%4"})
                        plain = loop.visible_lead_context(cfg, server, observed)
                        detailed = loop.visible_lead_context(cfg, server, observed, detailed=True)
                    now, data = _mixed_snapshot()
                    data["leads"] = {"lead": "%4"}
                    data["lead_context"] = plain
                    line = status.members(data, {1: "1", 2: "2"}, None)[0]
                    self.assertIn(f"{COUNTS[agent]['context_left']}% context left", line)
                    self.assertIn("  ".join(f"context {text} tokens" for text in LINES[agent]), line)
                    self.assertEqual("example low" in line or "example  low" in line, agent != "codex")
                    data["lead_context"] = detailed
                    row = dash.members_part(data, now, 130)[4][0]
                    self.assertIn(COMPACT[agent], dash.plain([row]))
                    self.assertIn(f"Context window   {COUNTS[agent]['context_window_size']:,} tokens", row.details)


if __name__ == "__main__":
    unittest.main()
