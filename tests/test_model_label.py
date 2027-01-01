"""One label for the model and its effort, in the Members rows, their details and the text status."""
from copy import deepcopy
import re
import unittest

import test_eng
import dash
from test_agy_context_view import snapshot
from views import status
from views.cells import cells
from views.context import model_label


def team(*seen, role=None, agent="agy"):
    """The first reading is also the lead's."""
    data, ids = snapshot(), [f"m{i}" for i in range(len(seen))]
    seen = [dict(dict(agent=agent, state="idle", quota=50), **one) for one in seen]
    data.update(names={m: f"worker-{m}" for m in ids}, members={m: [] for m in ids}, plain=dict.fromkeys(ids, "free"),
                states=dict(zip(ids, seen)), leads={"lead": "%1"}, lead_context={"lead": seen[0]})
    if role:
        data["model_roles"] = {m: dict(model=role, seniority="staff", family_rank="staff") for m in ids}
    return data


def lines(data, width):
    panel = dash.members_part(data, 100, width)
    return dash.plain(dash.panel(panel, 9, width, 10, False)).splitlines()[1:len(panel[4]) + 1]


class ModelLabel(unittest.TestCase):
    def test_effort_is_added_once(self):
        for model, effort, label in (
                ("sample-4-1", "medium", "sample-4-1 (medium)"), ("Sample Nova (High)", "high", "Sample Nova (High)"),
                ("Sample(high)", "HIGH", "Sample (high)"), ("sample-4-high", "high", "sample-4 (high)"),
                ("Sample High", "high", "Sample (High)"), ("sample-(high)", "high", "sample (high)"), ("sample-max", "max", "sample (max)"),
                ("high-sample", "high", "high-sample (high)"), ("high", "high", "high (high)"), ("samplehigh", "high", "samplehigh (high)"),
                ("sample-aXb", "a.b", "sample-aXb (a.b)"), ("sample-a.b", "a.b", "sample (a.b)"),
                ("sample", None, "sample"), ("sample", " ", "sample"), ("Sample (High)", "", "Sample (High)"), (None, "high", ""), ("", None, "")):
            with self.subTest(model=model, effort=effort):
                self.assertEqual(model_label(model, effort), label)

    def test_the_effort_in_the_name_wins_over_another_one(self):
        for model, label in (("Sample (Low)", "Sample (Low)"), ("Sample (Max)", "Sample (Max)"), ("sample-low", "sample (low)"),
                             ("sample-xhigh", "sample (xhigh)"), ("sample-max", "sample-max (high)"),    # "max" may be a name
                             ("Sample (Preview)", "Sample (Preview) (high)"), ("Sample (Preview) (Low)", "Sample (Preview) (Low)")):
            for agent in ("agy", "codex", "claude"):
                with self.subTest(model=model, agent=agent):
                    data = team(dict(model=model, effort="high"), agent=agent, role="planned")
                    self.assertEqual(model_label(model, "high"), label)
                    for shown in (*lines(data, 120), status.members(data, {}, None)[1]):
                        self.assertIn(label + " ", shown)
                    for row in dash.members_part(data, 100, 120)[4]:
                        self.assertIn(label, row.details)

    def test_every_view_and_agent_shows_the_same_label_and_keeps_the_reading(self):
        for agent in ("agy", "codex", "claude"):
            for model in ("sample-nova", "sample-nova-high", "sample-nova (HIGH)"):
                with self.subTest(agent=agent, model=model):
                    data = team(dict(model=model, effort="high"), agent=agent, role="planned")
                    before = deepcopy(data)
                    label = "sample-nova (HIGH)" if "HIGH" in model else "sample-nova (high)"
                    text = status.members(data, {}, None)
                    # A Codex lead has no model in the text status.
                    for shown in (*lines(data, 120), *(text[1:2] if agent == "codex" else text[:2])):
                        self.assertIn(label, shown)
                        self.assertEqual(shown.casefold().count("high"), 1, shown)
                    for row in dash.members_part(data, 100, 120)[4]:
                        self.assertIn(label, row.details)
                        self.assertEqual("\n".join(row.details).casefold().count("high"), 1)
                        self.assertFalse([d for d in row.details if d.startswith("Effort")])
                    self.assertEqual(data, before)

    def test_missing_model_or_effort(self):
        data = team(dict(effort="high"), dict(model="sample"))
        for shown in lines(data, 120)[:2]:
            self.assertNotIn("high", shown)
        self.assertIn("Effort   high", dash.members_part(data, 100, 120)[4][1].details)
        self.assertIn("agy  high  quota", status.members(data, {}, None)[1])
        self.assertIn("agy  sample  quota", status.members(data, {}, None)[3])
        for agent in ("agy", "codex", "claude"):
            planned = team(dict(effort="high"), {}, agent=agent, role="sample-plan")
            text = status.members(planned, {}, None)
            self.assertIn("  sample-plan (high)  ", text[1])
            self.assertIn("  sample-plan  ", text[3])
            self.assertIn("sample-plan (high) ", lines(planned, 120)[1])

    def test_columns_align_and_a_cut_never_leaves_an_open_parenthesis(self):
        for agent in ("agy", "codex", "claude"):
            for name in ("Sample", "Sample Nova Long", "Sample Nova (Preview) Extra", "Sample " + "x" * 60):
                data = team(dict(model=name, effort="xhigh"), dict(model=name), dict(model="Sample (Medium)", effort="medium"), {}, agent=agent)
                for width in range(40, 141):
                    with self.subTest(agent=agent, name=name, width=width):
                        shown = lines(data, width)
                        members = shown[1:]
                        for icon in ("🧠", "🔋"):
                            self.assertEqual(len({cells(line[:line.index(icon)]) for line in members if icon in line}), 1, members)
                        for line in shown:
                            self.assertLessEqual(cells(line), width)
                            model = line.replace(" (lead)", "")
                            self.assertEqual(model.count("("), model.count(")"), line)
                            self.assertNotRegex(model, r"\((?!xhigh\)|medium\)|Medium\)|Preview\))")

    def test_a_cut_model_keeps_its_effort_at_standard_width(self):
        for agent in ("agy", "codex", "claude"):
            for width in (90, 120):
                with self.subTest(agent=agent, width=width):
                    for line in lines(team(dict(model="Sample " + "x" * 60, effort="xhigh"), agent=agent), width):
                        self.assertRegex(line, r"Sample x*… \(xhigh\) +💤 idle")

    def test_no_gap_is_left_where_a_narrow_row_drops_the_effort(self):
        dropped = set()
        for width in range(40, 80):
            line = lines(team(dict(model="Sample Nova", effort="xhigh")), width)[1]
            if "Sample Nova" in line and "(" not in line:
                compact = width < 60
                dropped.add(compact)
                self.assertIn("Sample Nova 💤 - " if compact else "Sample Nova 💤 idle ", line)
        self.assertEqual(dropped, {True, False})


if __name__ == "__main__":
    unittest.main()
