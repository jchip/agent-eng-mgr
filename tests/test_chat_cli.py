"""Focused CLI tests for team chat and top-level inbox using a fake chat service."""
from contextlib import redirect_stdout
import io
import json
from unittest.mock import patch

from test_eng import Case, eng
from domain.errors import No
from engine import task_activity


class FakeChatService:
    def __init__(self):
        self.calls = []
        self.inbox_data = {
            "conversations": [
                {
                    "id": "d1",
                    "kind": "dm",
                    "name": "ben",
                    "unread": 2,
                    "muted": False,
                    "last": {"id": 12, "sender": "ben", "body": "check \x1b[31mthis\x1b[0m\x07", "at": 100.0, "task": 5},
                },
                {"id": "r1", "kind": "room", "name": "build", "unread": 0, "muted": True, "last": None},
            ],
            "invites": [{"id": "g2", "name": "review", "inviter": "ada"}],
        }
        self.threads = {
            "d1": {
                "id": "d1",
                "name": "ben",
                "messages": [
                    {"id": 11, "sender": "ben", "body": "first line", "at": 99.0, "task": None},
                    {"id": 12, "sender": "ben", "body": "check \x1b[31mthis\x1b[0m\x07", "at": 100.0, "task": 5},
                ],
            }
        }
        self.rooms_data = {"rooms": [{"id": "r1", "name": "build", "topic": "CI \x1b[2Jstatus", "count": 2, "joined": True}]}
        self.members_data = {"members": ["lead", "ada", "ben"]}

    def run(self, db, cfg, who, op, **kw):
        self.calls.append((who, op, kw))
        if op == "inbox":
            return self.inbox_data
        if op == "read":
            return self.threads.get(kw["ref"], {"id": kw["ref"], "name": kw["ref"], "messages": []})
        if op == "rooms":
            return self.rooms_data
        if op == "members":
            return self.members_data
        if op in ("dm", "send"):
            return {"id": "d1" if op == "dm" else kw["ref"], "message_id": 42}
        if op == "group_create":
            return {"id": "g2"}
        if op == "room_create":
            return {"id": "r3"}
        return {"id": kw.get("ref", "d1")}

    def first(self, db, who, ref, limit):
        self.calls.append((who, "unread", {"ref": ref, "limit": limit}))
        return self.threads[ref]["messages"][:limit]


class ChatCLI(Case):
    def setUp(self):
        super().setUp()
        self.svc = FakeChatService()

    def run_cli(self, *args, stdin_text=None):
        out = io.StringIO()
        with patch.object(eng._dispatch, "chat_run", self.svc.run), \
                patch("cli.chat.chat_unread.first", self.svc.first), redirect_stdout(out):
            if stdin_text is not None:
                with patch("sys.stdin", io.StringIO(stdin_text)):
                    eng.main(list(args))
            else:
                eng.main(list(args))
        return out.getvalue()

    def test_top_level_inbox_and_chat_list_inbox_aliases(self):
        text = self.run_cli("inbox", "--from", "ada", "--dir", self.team)
        self.assertIn("d1 (dm: ben, unread 2)", text)
        self.assertIn("#12 ben (member) [task 5]: check this", text)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("\x07", text)
        self.assertIn("aem chat read d1 --from ada", text)
        self.assertIn("aem chat ack d1 --through 12 --from ada", text)
        self.assertIn("invite [g2] review from ada (member)", text)
        # Never acknowledges implicitly.
        self.assertEqual([op for _, op, _ in self.svc.calls], ["inbox", "unread"])

        self.svc.calls.clear()
        list_out = self.run_cli("chat", "list", "--from", "ada", "--dir", self.team)
        inbox_out = self.run_cli("chat", "inbox", "--from", "ada", "--dir", self.team)
        self.assertEqual(list_out, inbox_out)
        self.assertEqual([op for _, op, _ in self.svc.calls], ["inbox", "inbox"])

        json_out = json.loads(self.run_cli("inbox", "--from", "ada", "--dir", self.team, "--json"))
        self.assertIn("inbox", json_out)
        self.assertEqual(json_out["threads"][0]["id"], "d1")

    def test_command_warning_is_system_information_in_the_member_inbox(self):
        alert = {"key": "session details", "task": 5, "text": "\x1b[31mStill waiting\nNext line\x07"}
        with patch.object(task_activity, "shell_alert", return_value=alert, create=True) as lookup:
            args = ("inbox", "--from", "ada", "--dir", self.team)
            text = self.run_cli(*args)
            self.assertIn("System | Command warning (task 5) — Still waiting Next line", text)
            self.assertIn("peer | #12", text)
            self.assertNotIn("\x1b", text)
            self.assertNotIn("\x07", text)
            raw = self.run_cli(*args, "--json")
            self.assertNotIn("\x1b", raw)
            data = json.loads(raw)
            self.assertEqual(data["command_warning"], {"task": 5, "text": alert["text"]})
            self.assertEqual([thread["id"] for thread in data["threads"]], ["d1"])
            self.assertNotIn("session details", text + raw)
            self.assertNotIn("command_warning", self.run_cli("inbox", "--from", "lead", "--dir", self.team, "--json"))
            self.assertNotIn("command_warning", self.run_cli("chat", *args, "--json"))
            self.assertEqual([call.args[1] for call in lookup.call_args_list], ["ada", "ada"])

            self.svc.inbox_data = {"conversations": [], "invites": []}
            text = self.run_cli(*args)
            self.assertEqual(text.strip(), "System | Command warning (task 5) — Still waiting Next line")

    def test_people_rooms_and_members_discovery(self):
        people = self.run_cli("chat", "people", "--from", "lead", "--dir", self.team)
        self.assertIn("lead\tlead\tlead", people)
        self.assertIn("ada\tmember\t", people)
        people_json = json.loads(self.run_cli("chat", "people", "--from", "lead", "--dir", self.team, "--json"))
        self.assertTrue(any(p["id"] == "lead" and p["role"] == "lead" for p in people_json["people"]))
        self.assertTrue(any(p["id"] == "ada" and p["role"] == "member" for p in people_json["people"]))

        rooms = self.run_cli("chat", "rooms", "--from", "ada", "--dir", self.team)
        self.assertIn("[r1] build (2 members, joined) - CI status", rooms)
        self.assertNotIn("\x1b", rooms)

        members = self.run_cli("chat", "members", "r1", "--from", "ada", "--dir", self.team)
        self.assertIn("lead (lead)", members)
        self.assertIn("ada (member)", members)

    def test_dm_send_stdin_no_echo_and_body_validation(self):
        secret_body = "hello from stdin\nsecond line"
        out = self.run_cli("chat", "dm", "ben", "--from", "ada", "--dir", self.team,
                           "--stdin", "--task", "7", "--request-id", "req-1", stdin_text=secret_body + "\n")
        self.assertIn("sent to d1 (message #42)", out)
        self.assertNotIn("hello from stdin", out)
        self.assertEqual(self.svc.calls[-1], ("ada", "dm", {
            "target": "ben", "body": secret_body, "task": 7, "request_id": "req-1"
        }))

        out2 = self.run_cli("chat", "send", "r1", "pos body", "--from", "ben", "--dir", self.team, "--json")
        self.assertEqual(json.loads(out2), {"id": "r1", "message_id": 42})

        for bad_args, stdin_val in (
            (["chat", "dm", "ben", "text", "--stdin", "--from", "ada", "--dir", self.team], "more"),
            (["chat", "dm", "ben", "--from", "ada", "--dir", self.team], None),
            (["chat", "dm", "ben", "   ", "--from", "ada", "--dir", self.team], None),
            (["chat", "dm", "ben", "bad\x07bell", "--from", "ada", "--dir", self.team], None),
            (["chat", "dm", "ben", "x" * 4001, "--from", "ada", "--dir", self.team], None),
        ):
            with self.subTest(bad_args=bad_args):
                with self.assertRaises((No, SystemExit)):
                    self.run_cli(*bad_args, stdin_text=stdin_val)

    def test_group_room_invite_read_ack_and_membership_ops(self):
        self.run_cli("chat", "group", "create", "review", "--invite", "ben", "--invite", "lead",
                     "--from", "ada", "--dir", self.team)
        self.assertEqual(self.svc.calls[-1], ("ada", "group_create", {"name": "review", "invite": ["ben", "lead"]}))

        self.run_cli("chat", "room", "create", "build", "--topic", "CI", "--from", "lead", "--dir", self.team)
        self.assertEqual(self.svc.calls[-1], ("lead", "room_create", {"name": "build", "topic": "CI"}))

        self.run_cli("chat", "invite", "g2", "cleo", "--from", "ada", "--dir", self.team)
        self.assertEqual(self.svc.calls[-1], ("ada", "invite", {"ref": "g2", "target": "cleo"}))

        read_out = self.run_cli("chat", "read", "d1", "--after", "10", "--before", "20", "--limit", "5",
                                "--from", "ada", "--dir", self.team)
        self.assertIn("#11 ben (member): first line", read_out)
        self.assertEqual(self.svc.calls[-1], ("ada", "read", {"ref": "d1", "after": 10, "before": 20, "limit": 5}))

        self.run_cli("chat", "ack", "d1", "--through", "12", "--from", "ada", "--dir", self.team)
        self.assertEqual(self.svc.calls[-1], ("ada", "ack", {"ref": "d1", "through": 12}))

        for op in ("accept", "decline", "join", "leave", "mute", "unmute"):
            out = self.run_cli("chat", op, "g2", "--from", "ada", "--dir", self.team)
            self.assertIn(f"{op}: g2", out)
            self.assertEqual(self.svc.calls[-1], ("ada", op, {"ref": "g2"}))
