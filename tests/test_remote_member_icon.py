"""Remote member labels in the central dashboard's Members pane."""
import time

from test_eng import Case, eng
from store.state import value
import dash
from views.cells import cells


class RemoteMemberIcon(Case):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.data = dash.snapshot()
        model = dict(model="example-model", model_source="state")
        self.data.update(
            leads={"lead": "%1"},
            lead_context={"lead": dict(model, state="busy")},
            members={"local-id": [], "online-id": [], "offline-id": [], "lost-id": []},
            names={"local-id": "Peer", "online-id": "開発-example-long-worker", "offline-id": "Relay", "lost-id": "Scout"},
            plain={"local-id": "free", "online-id": "works", "offline-id": "waits", "lost-id": "waits"},
            states={"local-id": dict(model, state="idle"), "online-id": dict(model, state="busy"),
                    "offline-id": dict(state="unreadable"), "lost-id": dict(state="gone")},
            out={}, activity_since={}, context={},
        )

    def set_remotes(self):
        self.data["remote"] = {
            f"{presence}-id": dict(host="example.test", connector="example-connector", presence=presence)
            for presence in ("online", "offline", "lost")
        }

    def test_mixed_rows_keep_status_and_columns_at_narrow_and_wide_widths(self):
        self.set_remotes()
        for width, frame in ((44, False), (76, False), (120, True)):
            with self.subTest(width=width):
                part = dash.members_part(self.data, self.now, width, frame=frame)
                lead, local, online, offline, lost = part[4]
                self.assertEqual([row[0][0] for row in part[4]], ["🔶 "] * 5)
                self.assertEqual([row[1][0].strip() for row in (lead, local, offline, lost)],
                                 ["lead 🧭", "Peer", "Relay 🌐", "Scout 🌐"])
                label = online[1][0].strip()
                self.assertTrue(label.startswith("開発"), label)
                self.assertTrue(label.endswith("… 🌐"), label)
                for row, icon in zip(part[4], ("🟢 ", "💤 ", "🟢 ", "⏳ ", "👻 ")):
                    self.assertIn((icon, ""), row)
                self.assertLessEqual(cells(label), 22 if width >= 100 else 12)

                rows = part[4] if width >= 60 else part[4][1:]
                lines = ["".join(text for text, _ in row) for row in rows]
                for token in ("🧠", "🔋"):
                    self.assertEqual(len({cells(line[:line.index(token)]) for line in lines}), 1, lines)
                shown = dash.plain(dash.panel(part, len(part[4]), width, len(part[4]) + (2 if frame else 1), frame))
                self.assertIn("🔶 " + label, shown)

    def test_selected_remote_keeps_its_id_full_name_and_connector_details(self):
        self.set_remotes()
        part = dash.members_part(self.data, self.now, 44)
        nav = dash.Navigation()
        nav.bind([part])
        nav.keys(b"\x1b[B\x1b[B ")
        self.assertEqual(nav.selected["Members"], "online-id")
        self.assertEqual(nav.popup.key, "online-id")
        self.assertEqual(nav.popup.title, "Member · 開発-example-long-worker")
        self.assertIn("example.test online via example-connector · works", nav.popup.details)

    def test_a_paused_team_still_shows_the_configured_assistants(self):
        """Mode off gives no readings of the leads. Their state is then unknown, not guessed."""
        cfg = eng.team()
        cfg["meta"].update(lead=["lead", "second"], lead_agents={"second": "codex"}, lead_panes={"lead": "%91", "second": "%92"})
        cfg["members"]["ada"]["agent"] = "agy"
        eng.write(cfg)
        with eng.data() as db:
            value(db, "mode", "off")
            value(db, "states", {})
        data = dash.snapshot()
        self.assertFalse(data.get("lead_context"))
        rows = {row.key: row for row in dash.members_part(data, self.now, 120)[4]}
        for key, sign, name in ((("lead", "lead"), "🔶 ", "Claude Code"), (("lead", "second"), "🌀 ", "Codex"), ("ada", "✨ ", "agy")):
            self.assertEqual(rows[key][0][0], sign)
            self.assertIn(f"Agent   {name}", rows[key].details)
            if key != "ada":
                self.assertIn(("❔ ", ""), rows[key])
                self.assertIn("Status   unknown", rows[key].details)

    def test_all_names_start_directly_after_the_assistant(self):
        self.data["members"] = {"local-id": []}
        self.data.pop("remote", None)
        for width in (44, 120):
            with self.subTest(width=width):
                lead, local = dash.members_part(self.data, self.now, width)[4]
                self.assertEqual(lead[:2], [("🔶 ", ""), ("lead 🧭 ", "bold")])
                self.assertEqual(local[0], ("🔶 ", ""))
                self.assertTrue(local[1][0].startswith("Peer "))
                self.assertNotIn("🌐", "".join(text for text, _ in lead + local))
