"""Layout D and the chat summary, against a stand-in for engine.chat."""
import dataclasses
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import dash
from domain.errors import No
from views.chat_state import PASTE, PASTE_END


class Service:
    """Holds what the contract's operations return and records each call."""
    def __init__(self):
        self.calls, self.fail = [], None
        self.messages = [{"id": i, "sender": "ada", "body": f"note {i}", "at": 0.0, "task": None} for i in range(1, 41)]
        self.unread = 2
        self.created, self.muted = [], set()

    def __call__(self, db, cfg, who, op, **kw):
        self.calls.append((who, op, kw))
        if self.fail == op:
            raise No("refused here")
        if op == "inbox":
            return {"conversations": [{"id": "g2", "kind": "group", "name": "review", "unread": 0, "muted": "g2" in self.muted, "last": None},
                                      {"id": "d1", "kind": "dm", "name": "ada", "unread": self.unread, "muted": "d1" in self.muted, "last": None},
                                      *self.created],
                    "invites": [{"id": "g9", "name": "plans", "inviter": "ben"}]}
        if op == "rooms":
            return {"rooms": [{"id": "r3", "name": "build", "topic": "builds", "count": 2, "joined": False}]}
        if op == "read":
            rows = [m for m in self.messages if m["id"] < kw.get("before", 10**9) and m["id"] > kw.get("after", 0)]
            rows = rows[:kw["limit"]] if "after" in kw else rows[-kw["limit"]:]
            result = next((c for c in self.created if c["id"] == kw["ref"]), {})
            return {"id": kw["ref"], "name": result.get("name", "ada"), "messages": rows}
        if op in ("room_create", "group_create"):
            kind = op.split("_")[0]
            ref = kind[0] + "10"
            self.created.append(dict(id=ref, kind=kind, name=kw["name"], unread=0, muted=False, last=None))
            return {"id": ref}
        if op == "mute":
            self.muted.add(kw["ref"])
        elif op == "unmute":
            self.muted.discard(kw["ref"])
        return {"id": kw.get("ref", "d1")}

    def writes(self):
        return [c for c in self.calls if c[1] not in ("inbox", "rooms", "read")]


class ChatUI(Case):
    def setUp(self):
        with patch("window.server", return_value=None):
            super().setUp()
        self.service = Service()
        source = dataclasses.replace(dash._source, chat=self.service)
        scope = patch.object(dash, "_source", source)
        scope.start()
        self.addCleanup(scope.stop)
        self.screen = dash.Screen(False)
        self.chat = self.screen.nav.chat

    def draw(self, keys=b"", width=120, height=30):
        self.screen.keys(keys)
        frame = self.screen.lines(width, height)
        self.assertEqual(len(frame), height)
        self.assertEqual({dash.cells("".join(t for t, _ in row)) for row in frame}, {width})
        return dash.plain(frame)

    def test_summary_and_quick_open_without_marking_read(self):
        self.draw(b"m")
        shown = self.draw(b"m")
        self.assertEqual(self.screen.nav.layout, "A")
        self.assertIn("2 unread", shown.splitlines()[0])
        self.assertIn("1 invite [M]", shown.splitlines()[0])
        self.assertIn("Members", shown)
        opened = self.draw(b"M")
        self.assertEqual((self.screen.nav.layout, self.chat.open), ("D", "d1"))
        self.assertIn("note 40", opened)
        self.assertIn("as lead (lead) [i]", opened)
        self.assertEqual(self.service.writes(), [])

    def test_a_paste_is_marked_only_while_chat_is_shown(self):
        self.assertEqual(self.screen.paste_mode(), "")
        self.draw(b"m")
        self.assertEqual((self.screen.paste_mode(), self.screen.paste_mode()), ("\x1b[?2004h", ""))
        self.draw(b"m")
        self.assertEqual(self.screen.paste_mode(), "\x1b[?2004l")

    def test_l_goes_c_d_a(self):
        for layout in "DABC":
            self.draw(b"l")
            self.assertEqual(self.screen.nav.layout, layout)

    def test_old_shortcuts_leave_chat(self):
        self.draw(b"mb")
        self.assertEqual((self.screen.nav.layout, self.screen.nav.pane), ("C", "Tasks"))

    def test_ack_is_explicit_and_covers_only_what_is_on_screen(self):
        self.draw(b"m")
        self.draw(b"\x1b[A" * 9)
        newest = self.chat.seen
        self.assertLess(newest, 40)
        self.draw(b"k")
        self.assertEqual(self.service.writes(), [("lead", "ack", {"ref": "d1", "through": newest})])

    def test_nothing_is_marked_while_the_thread_is_hidden(self):
        self.draw(b"m", width=60)
        self.draw(b"\t", width=60)
        self.draw(b"k", width=60)
        self.assertEqual(self.service.writes(), [])

    def test_compose_takes_every_key_and_sends_once(self):
        self.draw(b"m")
        shown = self.draw(b"rqlmab \xc3")
        self.assertIn("Enter send", shown)
        self.draw(b"\xa9\x0ex\x7fy")
        self.assertEqual(self.service.writes(), [])
        self.assertFalse(self.screen.keys(b"q"))
        self.draw(b"\n\n")
        (who, op, kw), = self.service.writes()
        self.assertEqual((who, op, kw["ref"], kw["body"]), ("lead", "send", "d1", "qlmab é\nyq"))
        self.assertTrue(kw["request_id"])
        self.assertIsNone(self.chat.composer)

    def test_a_paste_neither_sends_nor_commands(self):
        self.draw(b"m")
        self.draw(b"r" + PASTE + b"one\ntwo\x1b" + PASTE_END)
        self.assertEqual(self.chat.text(), "one\ntwo")
        self.draw(b"\x1b")
        self.assertIsNone(self.chat.composer)
        self.assertFalse(self.screen.keys(PASTE + b"qx" + PASTE_END))
        self.assertEqual(self.screen.nav.layout, "D")
        self.assertEqual(self.service.writes(), [])

    def test_a_failed_send_keeps_the_draft_and_its_request_id(self):
        self.draw(b"m")
        self.service.fail = "send"
        self.assertIn("refused here", self.draw(b"rhello\n"))
        self.assertEqual(self.chat.text(), "hello")
        self.service.fail = None
        self.draw(b"\n")
        first, second = self.service.writes()
        self.assertEqual(first[2], second[2])

    def test_identity_is_explicit_and_drafts_stay_with_it(self):
        self.draw(b"m")
        self.draw(b"rmine\x1b")
        self.draw(b"i\x1b[B\n")
        who = self.chat.data["who"]
        self.assertNotEqual(who, "lead")
        self.assertIn(f"as {who} (member)", self.draw())
        self.assertNotIn("draft kept", self.draw())
        self.draw(b"u")
        self.draw(b"r")
        self.assertEqual(self.chat.text(), "")

    def test_taking_the_same_identity_keeps_the_view(self):
        self.draw(b"m")
        self.draw(b"i\n")
        self.assertEqual(self.chat.open, "d1")

    def test_direct_message_to_a_chosen_person(self):
        self.draw(b"m")
        self.draw(b"n\nhi\n")
        (who, op, kw), = self.service.writes()
        self.assertEqual((who, op, kw["body"]), ("lead", "dm", "hi"))
        self.assertNotEqual(kw["target"], "lead")

    def test_room_and_group_creation_keep_separate_drafts_and_allow_invites(self):
        self.assertIn("o room g grp t mute", self.draw(b"M", width=20, height=8))
        self.draw(b"o" + PASTE + b"work\nbench\x7f" + PASTE_END)
        self.assertEqual(self.chat.text(), "work bench")
        self.assertEqual(self.service.writes(), [])
        self.draw(b"\x1bgplanning\x1b")
        self.draw(b"o\n\n")
        self.assertEqual(self.service.writes(), [("lead", "room_create", {"name": "work bench"})])
        self.assertEqual(self.chat.open, "r10")
        self.draw(b"g\n")
        shown = self.draw(b"v\n", width=40)
        self.assertIn("Group · planning", shown)
        self.assertEqual(self.service.writes()[1:], [("lead", "group_create", {"name": "planning"}),
                                                    ("lead", "invite", {"ref": "g10", "target": "ada"})])

    def test_creation_failure_keeps_the_draft_and_paste_cannot_launch_actions(self):
        self.draw(b"M" + PASTE + b"ogtv\n" + PASTE_END)
        self.assertEqual(self.service.writes(), [])
        self.service.fail = "group_create"
        self.assertIn("refused here", self.draw(b"gplanning\n"))
        self.assertEqual(self.chat.text(), "planning")
        self.service.fail = None
        self.draw(b"\n")
        self.assertIsNone(self.chat.composer)
        self.assertEqual(self.service.writes(), [("lead", "group_create", {"name": "planning"})] * 2)

    def test_mute_toggles_current_chat_and_c_keeps_existing_hints(self):
        shown = self.draw(width=140)
        self.assertIn("M chat", shown.splitlines()[-1])
        self.assertIn("Space details  Enter/w window", shown.splitlines()[-1])
        self.draw(b"M")
        self.draw(b"t")
        self.draw(b"t")
        self.assertEqual(self.service.writes(), [("lead", "mute", {"ref": "d1"}),
                                                 ("lead", "unmute", {"ref": "d1"})])
        self.draw(b"\t" + b"t")
        self.assertEqual(len(self.service.writes()), 2)

    def test_creation_invite_and_mute_with_the_real_service(self):
        with patch.object(dash, "_source", dataclasses.replace(dash._source, chat=None)):
            self.draw(b"M")
            self.assertIn("room created", self.draw(b"oworkbench\n"))
            self.assertEqual(self.chat.data["rooms"][0]["name"], "workbench")
            self.assertIn("group created", self.draw(b"greview\n"))
            ref = self.chat.open
            self.assertIn("invited", self.draw(b"v\n"))
            self.draw(b"t")
            self.assertTrue(next(c for c in self.chat.data["conversations"] if c["id"] == ref)["muted"])
            self.draw(b"t")
            self.assertFalse(next(c for c in self.chat.data["conversations"] if c["id"] == ref)["muted"])

    def test_invitations_rooms_and_leaving(self):
        self.draw(b"m")
        self.chat.pane, self.chat.selected["Chats"] = "Chats", "g9"
        self.draw(b"y")
        self.chat.pane, self.chat.selected["Chats"] = "Chats", "g9"
        self.draw(b"x")
        self.chat.pane, self.chat.selected["Chats"] = "Chats", "g2"
        self.assertIn("press x again", self.draw(b"x"))
        self.assertEqual([c[1] for c in self.service.writes()], ["accept", "decline"])
        self.draw(b"x")
        self.chat.pane = "Rooms"
        self.draw(b"j")
        self.assertEqual([c[1:] for c in self.service.writes()][2:], [("leave", {"ref": "g2"}), ("join", {"ref": "r3"})])

    def test_pages(self):
        self.draw(b"m")
        older = self.draw(b"\x1b[5~")
        self.assertEqual(self.chat.page, ("before", 11))
        self.assertIn("note 10", older)
        self.assertIn("no older messages", self.draw(b"\x1b[5~\x1b[5~") + self.draw(b"\x1b[5~"))
        self.draw(b"\x1b[F")
        self.assertIsNone(self.chat.page)

    def test_a_failed_reload_keeps_the_last_data(self):
        self.draw(b"m")
        self.draw(b"n")
        self.service.fail = "inbox"
        self.chat.dirty = True
        self.assertIn("refused here", self.draw(b""))
        self.draw(b"\nhi")
        self.assertEqual(self.chat.text(), "hi")

    def test_every_size_and_hostile_text(self):
        self.service.messages = [{"id": 1, "sender": "ada", "body": "a\x1b[2J\x07b\n" + "界" * 200, "at": 0.0, "task": 4}]
        self.draw(b"m")
        for width, height in ((1, 1), (20, 3), (40, 8), (80, 24), (200, 60)):
            with self.subTest(size=(width, height)):
                for keys in (b"", b"\t", b"\t", b"\t", b"r", b"\x1b", b"i", b"\x1b"):
                    self.assertNotIn("\x1b", self.draw(keys, width, height))
        self.assertIn("task #4", self.draw(width=120))

    def test_without_a_service_the_other_layouts_are_unchanged(self):
        with patch.object(dash, "_source", dataclasses.replace(dash._source, chat=None)), \
             patch("engine.chat_dashboard.service", return_value=None):
            self.assertIn("unavailable", self.draw(b"m"))
            self.assertNotIn("[M]", self.draw(b"m"))


if __name__ == "__main__":
    unittest.main()
