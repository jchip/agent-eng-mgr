"""The Members pane of one adapter is drawn by the same code as the team's."""
import unittest
from unittest.mock import patch

from test_members_alignment import _mixed_snapshot
from agents import remote_display
import dash
from views import adapter, dashboard_parts
from views.cells import cells

WORDS = {"busy": "works", "idle": "free", "waiting": "waits", "gone": "gone"}
ROWS = {
    "m1": dict(assistant="claude", state="busy", model="claude-test-4-6", effort="medium", used=136_000),
    "m2": dict(assistant="codex", state="idle", model="gpt-0.1-mini", effort="low", used=69_123, percent=77),
    "m3": dict(assistant="agy", state="waiting", model="Sample Helios (High)", used=4200),
    "m4": dict(assistant="codex", state="gone"),
}


def part(rows, width=120, **more): return dashboard_parts.adapter_members_part(rows, width, **more)
def text(row): return "".join(t for t, _ in row)


def team(rows):
    """The same readings in a team without tasks, leads or times."""
    _, data = _mixed_snapshot()
    data.update(leads={}, lead_context={}, tasks=[], activity_since={}, context={}, out={}, members={who: [] for who in rows},
                names={who: who for who in rows}, called={who: who for who in rows}, plain={who: WORDS[row["state"]] for who, row in rows.items()},
                states={who: {key: value for key, value in dict(state=row["state"], agent=row["assistant"], model=row.get("model"), effort=row.get("effort"),
                                                                used=row.get("used"), context_left=row.get("percent")).items() if value is not None}
                        for who, row in rows.items()})
    return data


class AdapterMembers(unittest.TestCase):
    def test_the_same_readings_give_the_same_cells_as_in_the_team(self):
        for width in (40, 60, 79, 80, 100, 120, 200):
            for frame in (False, True):
                with self.subTest(width=width, frame=frame):
                    mine, main = part(ROWS, width, frame=frame), dash.members_part(team(ROWS), 100, width, frame=frame)
                    self.assertEqual(mine[:4], main[:4])
                    for row, other in zip(mine[4], main[4]):
                        self.assertEqual((row.key, row.title), (other.key, other.title))
                        self.assertEqual([p for p in row if p[0]], other[:-1])              # all but the text about tasks
                        shared = [d for d in row.details if not d.startswith("State ")]
                        self.assertEqual(shared, other.details[1:])

    def test_both_use_one_row_builder_and_renderer(self):
        for name in ("_row_spec", "columns", "render_row"):
            with self.subTest(name=name), patch.object(dashboard_parts, name, wraps=getattr(dashboard_parts, name)) as used:
                part(ROWS)
                first = used.call_count
                dash.members_part(team(ROWS), 100, 120)
                self.assertEqual((first > 0, used.call_count), (True, 2 * first))

    def test_status_model_percent_and_exact_tokens(self):
        rows = {row.key: row for row in part(ROWS)[4]}
        for who, shown in dict(m1=("🔶", "🟢 working", "claude-test-4-6 (medium)"[7:], "136k"), m2=("🌀", "💤 idle", "gpt-0.1-mini (low)", "77% left"),
                               m3=("✨", "⏳ waiting", "Sample Helios (High)"), m4=("🌀", "👻 gone")).items():
            for piece in shown:
                self.assertIn(piece, text(rows[who]))
        self.assertLessEqual({"Context   69,123 tokens", "Context remaining   77%", "Agent   Codex", "State   idle"}, set(rows["m2"].details))
        self.assertIn("Context   136,000 tokens", rows["m1"].details)
        self.assertNotIn("%", text(rows["m1"]))
        self.assertIn("background command running", text(part({"m": dict(ROWS["m1"], state="shell")})[4][0]))

    def test_delivery_and_requests(self):
        for more, shown in ((dict(delivery="pending"), "delivery pending"), (dict(delivery="uncertain"), "delivery uncertain"),
                            (dict(pending=True), "request pending"), (dict(delivery="uncertain", pending=True), "delivery uncertain · request pending")):
            with self.subTest(shown=shown):
                row = part({"m": dict(ROWS["m1"], **more)})[4][0]
                self.assertIn((shown, "yellow"), row)
                self.assertIn(shown, row.details)
        self.assertNotIn("pending", text(part(ROWS)[4][0]))

    def test_nothing_is_made_up(self):
        for row in ({}, dict(state="unreadable"), dict.fromkeys(remote_display.member({}))):
            with self.subTest(row=row):
                shown = part({"m": row})[4][0]
                self.assertEqual(text(shown).split(), ["🤖", "m", "❔", "unknown", "-", "🧠", "-", "🔋", "-"])
                self.assertEqual(shown.details, ["State   unreadable", "Status   unknown", "Agent   unknown"])
        self.assertEqual(part({})[:4], ("👥", "Members", "blue", ""))
        self.assertEqual(part({})[4], [])
        for row in part(ROWS)[4]:
            self.assertFalse([d for d in row.details if d.startswith(("Quota", "Seniority", "Due"))])

    def test_wrong_types_unknown_fields_and_control_characters_stay_out(self):
        bad = dict(assistant="other", state=["busy"], model=7, effort={}, used=True, percent=101, pending="yes", delivery="secret",
                   pid=-1, pane="%1; x", session="secret", pin=["secret"], birth="secret", name=3)
        row = part({"m": bad})[4][0]
        self.assertEqual(row.details, ["State   unreadable", "Status   unknown", "Agent   unknown"])
        self.assertNotIn("secret", text(row) + row.title)
        row = part({"m": dict(ROWS["m1"], name="a\x1b[2Jb", model="x\x1b]0;y\x07z", effort="lo\nw", state="busy\x1b")})[4][0]
        self.assertFalse([c for c in text(row) + "".join(row.details) if ord(c) < 32])
        self.assertNotIn("\x1b", row.title)

    def test_pid_and_pane_only_in_the_popup(self):
        seen = remote_display.member(dict(ROWS["m2"], pid=4321, pane="%17", terminal="tmux", session="secret"))
        row = part({"m2": seen})[4][0]
        self.assertLessEqual({"PID   4321", "Pane   %17"}, set(row.details))
        self.assertNotIn("4321", text(row))
        self.assertNotIn("%17", text(row))
        self.assertFalse([d for r in part(ROWS)[4] for d in r.details if d.startswith(("PID", "Pane"))])

    def test_rows_of_the_adapter_view_fit_as_they_are(self):
        data = team(ROWS)
        data.update(adapters=dict(members={who: dict(assistant=row["assistant"], window=True, actions=[]) for who, row in ROWS.items()}, epochs={}))
        data["loop"] = dict(mode="live", beat=100)
        data["called"]["m1"] = "first"
        rows = adapter.models(data, 100)[("adapter", "embedded")]["rows"]
        shown = part(rows)[4]
        self.assertEqual([row.key for row in shown], list(ROWS))
        self.assertIn("first", text(shown[0]))
        self.assertIn("77% left", text(shown[1]))

    def test_every_size_is_filled_exactly(self):
        rows = dict(ROWS, long=dict(ROWS["m2"], name="a-very-long-name-with-宽-cells" * 2, model="m" * 80, pending=True, delivery="uncertain"))
        for width in (16, 30, 59, 60, 76, 80, 99, 100, 140, 240):
            for frame in (False, True):
                with self.subTest(width=width, frame=frame):
                    drawn = dash.panel(part(rows, width, frame=frame), len(rows), width, 9, frame)
                    self.assertEqual({cells(text(row)) for row in drawn}, {width})
                    self.assertEqual(len(drawn), 9)

    def test_the_key_stays_that_of_the_member(self):
        """The selection follows the key, whatever the order, the shown name and the readings are."""
        moved = {who: dict(ROWS[who], name=f"new {who}", state="idle", percent=5, pending=True) for who in reversed(list(ROWS))}
        self.assertEqual([row.key for row in part(moved)[4]], list(moved))
        self.assertEqual([row.title for row in part(moved)[4]], [f"Member · new {who}" for who in moved])


if __name__ == "__main__":
    unittest.main()
