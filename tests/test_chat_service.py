"""The chat service in temporary teams: who sees what, and what survives."""
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch

from test_eng import Case, eng
from domain import chat as rules
from engine import chat
from store import chat as store
from store.db import col, snapshot_db


class ChatCase(Case):
    def setUp(self):
        super().setUp()
        self.cfg = eng.team()

    def go(self, who, op, **kw):
        with eng.data() as db:
            got = chat.run(db, self.cfg, who, op, **kw)
        self.assertEqual(json.loads(json.dumps(got)), got)
        return got

    def refuses(self, why, who, op, **kw):
        with eng.data() as db:
            store.ensure(db)
        before = self.dump()
        with self.assertRaisesRegex(eng.No, why):
            self.go(who, op, **kw)
        with self.assertRaisesRegex(eng.No, why), eng.data() as db:       # a caller that catches it finds nothing changed either
            try:
                chat.run(db, self.cfg, who, op, **kw)
            except eng.No:
                self.assertEqual(list(db.iterdump()), before)
                raise
        self.assertEqual(self.dump(), before)

    def dump(self):
        with eng.data() as db:
            return list(db.iterdump())

    def bodies(self, who, ref, **kw):
        return [m["body"] for m in self.go(who, "read", ref=ref, **kw)["messages"]]

    def inbox(self, who):
        return {c["id"]: c for c in self.go(who, "inbox")["conversations"]}

    def group(self, *others, name="review"):
        ref = self.go("ada", "group_create", name=name, invite=list(others))["id"]
        for who in others:
            self.go(who, "accept", ref=ref)
        return ref

    def leaves_team(self, who):
        with eng.data() as db:
            chat.remove(db, who)


class Direct(ChatCase):
    def test_a_pair_has_one_conversation_with_stable_ids(self):
        with patch("time.time", return_value=5.0):
            first = self.go("ada", "dm", target="ben", body="hello\nthere", task=self.add())
        self.assertEqual(first, {"id": "d1", "message_id": 1})
        self.assertEqual(self.go("ben", "dm", target="ada", body="hi"), {"id": "d1", "message_id": 2})
        self.assertEqual(self.go("ada", "dm", target="lead", body="other"), {"id": "d2", "message_id": 3})
        self.assertEqual(self.go("ada", "send", ref="ben", body="by name")["id"], "d1")
        got = self.go("ben", "read", ref="d1")
        self.assertEqual((got["id"], got["name"]), ("d1", "ada"))
        self.assertEqual(got["messages"][0], {"id": 1, "sender": "ada", "body": "hello\nthere", "at": 5.0, "task": 1})
        self.assertEqual([m["id"] for m in got["messages"]], [1, 2, 4])

    def test_nobody_else_can_tell_that_it_exists(self):
        self.go("ada", "dm", target="ben", body="secret")
        for ref in ("d1", "ada", "d9"):
            for op, more in (("read", {}), ("send", {"body": "x"}), ("members", {}), ("ack", {"through": 1}), ("mute", {})):
                with self.subTest(ref=ref, op=op):
                    self.refuses(f"^there is no conversation {ref}$", "cleo", op, ref=ref, **more)
        self.assertEqual(self.go("cleo", "inbox"), {"conversations": [], "invites": []})
        self.refuses("no group", "ada", "invite", ref="d1", target="cleo")
        self.refuses("no room", "ada", "join", ref="d1")
        self.refuses("muted, not left", "ada", "leave", ref="d1")

    def test_people_are_team_ids_or_unique_names(self):
        self.cfg["members"]["m1"] = {"name": "one"}
        self.cfg["members"]["m2"] = {"name": "same"}
        self.cfg["members"]["m3"] = {"name": "same"}
        self.cfg["members"]["m4"] = {"name": "ada"}
        self.assertEqual(self.go("ben", "dm", target="one", body="x")["id"], "d1")
        self.assertEqual(self.go("ben", "dm", target="m1", body="x")["id"], "d1")
        self.assertEqual(self.go("ben", "send", ref=self.go("ben", "dm", target="ada", body="x")["id"], body="y")["id"], "d2")
        self.assertEqual(self.go("ada", "members", ref="d2"), {"members": ["ada", "ben"]})        # the ID, not the name
        self.refuses("name of m2, m3: use an ID", "ben", "dm", target="same", body="x")
        self.refuses("nobody is not on the team", "ben", "dm", target="nobody", body="x")
        self.refuses("not on the team", "ben", "dm", target=None, body="x")
        self.refuses("another person", "ben", "dm", target="ben", body="x")
        self.refuses("one is not on the team", "one", "inbox")
        self.refuses("nobody is not on the team", "nobody", "inbox")


class Text(ChatCase):
    def test_a_body_is_bounded_plain_text(self):
        for body in ("x" * 4000, " two\n lines ", "é 漢 👩‍💻", "Run: rm; '#{x}'"):
            self.go("ada", "dm", target="ben", body=body)
            self.assertEqual(self.bodies("ben", "d1", limit=1), [body])
        for body in ("", " \n ", "x" * 4001, "a\x1b[2J", "a\rb", "a\tb", "a\x00", "a\x7f", "a\x9b", "\ud800", None, 7, b"x"):
            with self.subTest(body=body):
                self.refuses("^body: ", "ada", "dm", target="ben", body=body)
                self.refuses("^body: ", "ada", "send", ref="d1", body=body)

    def test_names_and_topics_are_one_line(self):
        self.assertEqual(self.go("ada", "room_create", name=" build ", topic=" all of it ")["id"], "r1")
        self.assertEqual(self.go("ben", "rooms")["rooms"], [{"id": "r1", "name": "build", "topic": "all of it", "count": 1, "joined": False}])
        for name in ("", " ", "x" * 61, "a\nb", "a\x1bb", "g2", "r10", None):
            with self.subTest(name=name):
                self.refuses("^name: ", "ada", "room_create", name=name)
                self.refuses("^name: ", "ada", "group_create", name=name, invite=[])
        for topic in ("x" * 201, "a\nb", None):
            self.refuses("^topic: ", "ada", "room_create", name="other", topic=topic)
        self.refuses("a room build already: r1", "ben", "room_create", name="build")

    def test_a_message_never_reaches_the_log_or_the_task(self):
        no = self.add()
        before = self.task(no)
        self.go("ada", "dm", target="ben", body="a secret body", task=no)
        with eng.data() as db:
            self.assertNotIn("a secret body", " ".join(map(str, col(db, "SELECT act FROM log") + col(db, "SELECT text FROM notice"))))
        self.assertEqual(self.task(no), before)
        for task, why in ((99, "no task 99"), (0, "^task: "), (True, "^task: "), ("1", "^task: "), (2 ** 70, "^task: ")):
            self.refuses(why, "ada", "dm", target="cleo", body="x", task=task)


class Retries(ChatCase):
    def test_a_request_id_belongs_to_one_message_of_one_sender(self):
        first = self.go("ada", "dm", target="ben", body="x", request_id="k")
        self.assertEqual(self.go("ada", "dm", target="ben", body="x", request_id="k"), first)
        self.assertEqual(self.go("ada", "send", ref="d1", body="x", request_id="k"), first)
        self.assertEqual(self.go("ada", "send", ref="ben", body="x", request_id="k"), first)
        self.assertEqual(self.go("ben", "send", ref="d1", body="x", request_id="k")["message_id"], 2)
        self.assertEqual(self.go("ada", "send", ref="d1", body="x")["message_id"], 3)
        self.go("ada", "dm", target="cleo", body="x")
        for op, more in (("dm", dict(target="ben", body="y")), ("dm", dict(target="cleo", body="x")), ("send", dict(ref="d2", body="x")),
                         ("dm", dict(target="ben", body="x", task=self.add()))):
            with self.subTest(more=more):
                self.refuses("used for another message", "ada", op, request_id="k", **more)
        for bad in ("", " ", "a\nb", "x" * 101, 7):
            self.refuses("^request_id: ", "ada", "dm", target="ben", body="x", request_id=bad)

    def test_a_retry_after_leaving_still_names_the_message(self):
        ref = self.group("ben")
        first = self.go("ben", "send", ref=ref, body="x", request_id="k")
        self.go("ben", "leave", ref=ref)
        self.assertEqual(self.go("ben", "send", ref=ref, body="x", request_id="k"), first)
        self.refuses("no conversation", "ben", "send", ref=ref, body="x", request_id="new")


class Groups(ChatCase):
    def test_an_invitation_shows_only_the_group_and_the_inviter(self):
        ref = self.go("ada", "group_create", name="review", invite=["ben", "ben", "ada", "lead"])["id"]
        self.go("ada", "send", ref=ref, body="before")
        self.assertEqual(self.go("ben", "inbox"), {"conversations": [], "invites": [{"id": ref, "name": "review", "inviter": "ada"}]})
        for op, more in (("read", {}), ("send", {"body": "x"}), ("members", {}), ("invite", {"target": "cleo"}), ("leave", {}), ("mute", {})):
            self.refuses("accept it first", "ben", op, ref="review", **more)
        self.refuses("no conversation", "cleo", "accept", ref=ref)
        self.refuses("no room", "ben", "join", ref=ref)
        self.assertEqual(self.go("ben", "accept", ref="review"), {"id": ref})
        self.refuses("no invitation", "ben", "accept", ref=ref)
        self.assertEqual(self.bodies("ben", ref), [])
        self.go("ada", "send", ref=ref, body="after")
        self.assertEqual(self.bodies("ben", ref), ["after"])
        self.assertEqual(self.go("ben", "members", ref=ref)["members"], ["ada", "ben"])
        self.go("lead", "decline", ref=ref)
        self.refuses("no conversation", "lead", "accept", ref=ref)

    def test_any_active_member_can_invite(self):
        ref = self.group("ben")
        self.go("ben", "invite", ref=ref, target="cleo")
        self.go("ada", "invite", ref=ref, target="cleo")
        self.assertEqual([i["inviter"] for i in self.go("cleo", "inbox")["invites"]], ["ben"])
        self.refuses("ada is in g1 already", "ben", "invite", ref=ref, target="ada")
        self.refuses("not on the team", "ben", "invite", ref=ref, target="nobody")
        self.refuses("not on the team", "ben", "group_create", name="x", invite=["ada", "nobody"])
        for bad in ("ada", None, 3):
            self.refuses("list of team IDs", "ben", "group_create", name="x", invite=bad)

    def test_a_new_membership_starts_after_what_was_missed(self):
        ref = self.group("ben")
        self.go("ada", "send", ref=ref, body="one")
        self.go("ben", "mute", ref=ref)
        self.go("ben", "leave", ref=ref)
        self.refuses("no conversation", "ben", "read", ref=ref)
        self.refuses("no conversation", "ben", "leave", ref=ref)
        self.go("ada", "send", ref=ref, body="missed")
        self.go("ada", "invite", ref=ref, target="ben")
        self.go("ben", "accept", ref=ref)
        self.assertEqual((self.bodies("ben", ref), self.bodies("ben", ref, after=0)), ([], []))
        self.assertEqual({k: self.inbox("ben")[ref][k] for k in ("unread", "muted", "last")}, {"unread": 0, "muted": False, "last": None})
        self.go("ada", "send", ref=ref, body="two")
        self.assertEqual(self.bodies("ben", ref, after=0), ["two"])
        self.assertEqual(self.bodies("ada", ref), ["one", "missed", "two"])

    def test_an_empty_group_is_over(self):
        ref = self.go("ada", "group_create", name="review", invite=["ben"])["id"]
        self.go("ada", "leave", ref=ref)
        self.assertEqual(self.go("ben", "inbox")["invites"], [])
        self.refuses("no conversation", "ben", "accept", ref=ref)

    def test_equal_group_names_need_the_id(self):
        a, b = self.group("ben"), self.group("ben")
        self.group("cleo", name="other")
        self.refuses(f"name of {a}, {b}: use an ID", "ben", "read", ref="review")
        self.assertEqual(self.go("ben", "read", ref=b)["id"], b)
        self.refuses("no conversation other", "ben", "read", ref="other")


class Rooms(ChatCase):
    def test_everybody_finds_a_room_but_only_members_use_it(self):
        ref = self.go("lead", "room_create", name="build")["id"]
        self.assertEqual(ref, "r1")
        self.go("lead", "send", ref="build", body="old")
        for op, more in (("read", {}), ("send", {"body": "x"}), ("members", {}), ("ack", {"through": 1}), ("leave", {})):
            self.refuses("r1: join it first", "ben", op, ref="build", **more)
        self.refuses("no invitation", "ben", "accept", ref=ref)
        self.assertEqual(self.go("ben", "join", ref="build"), {"id": ref})
        self.go("lead", "send", ref=ref, body="new")
        self.go("ben", "join", ref=ref)         # again: nothing is lost
        self.assertEqual(self.bodies("ben", ref), ["new"])
        self.refuses("anybody can join", "ben", "invite", ref=ref, target="ada")
        self.assertEqual([(r["count"], r["joined"]) for r in self.go("ben", "rooms")["rooms"]], [(2, True)])
        self.go("ben", "leave", ref=ref); self.go("lead", "leave", ref=ref)
        self.assertEqual([(r["count"], r["joined"]) for r in self.go("ben", "rooms")["rooms"]], [(0, False)])
        self.go("ben", "join", ref=ref)
        self.assertEqual(self.bodies("ben", ref), [])

    def test_a_reference_of_another_kind_or_size_names_nothing(self):
        self.go("ada", "room_create", name="build")
        for ref in ("g1", "d1", "r01", "r0", "r1 ", "R1", "r" + "9" * 30, "", None, 1):
            with self.subTest(ref=ref):
                self.refuses("no conversation", "ada", "read", ref=ref)


class Reading(ChatCase):
    def setUp(self):
        super().setUp()
        self.ref = self.group("ben")
        self.other = self.go("ada", "dm", target="ben", body="elsewhere")["id"]
        for n in range(40):
            self.go("ada", "send", ref=self.ref, body=str(n))

    def ids(self, **kw):
        return [m["id"] for m in self.go("ben", "read", ref=self.ref, **kw)["messages"]]

    def test_pages(self):
        self.assertEqual(self.ids(), list(range(12, 42)))
        self.assertEqual(self.ids(limit=2), [40, 41])
        self.assertEqual(self.ids(before=12, limit=3), [9, 10, 11])
        self.assertEqual(self.ids(after=0, limit=3), [2, 3, 4])
        self.assertEqual(self.ids(after=4, before=7), [5, 6])
        self.assertEqual(self.ids(after=41), [])
        self.assertEqual(len(self.ids(limit=100)), 40)
        for bad in (dict(limit=0), dict(limit=101), dict(limit=None), dict(limit=True), dict(after=-1), dict(after="1"), dict(before=1.5), dict(before=2 ** 70)):
            with self.subTest(bad=bad):
                self.refuses(f"^{next(iter(bad))}: ", "ben", "read", ref=self.ref, **bad)

    def unread(self, who="ben"):
        return self.inbox(who)[self.ref]["unread"]

    def test_only_an_ack_reads_and_only_forward(self):
        self.ids(); self.go("ben", "inbox")
        self.assertEqual((self.unread(), self.unread("ada")), (40, 0))
        self.go("ben", "ack", ref=self.ref, through=11)
        self.assertEqual(self.unread(), 30)
        for through in (5, 0, 1):
            self.go("ben", "ack", ref=self.ref, through=through)
            self.assertEqual(self.unread(), 30)
        self.go("ben", "ack", ref=self.ref, through=10 ** 9)            # not past the messages that are there
        self.assertEqual(self.unread(), 0)
        self.go("ada", "send", ref=self.ref, body="later")
        self.go("ben", "send", ref=self.ref, body="mine")
        self.assertEqual((self.unread(), self.unread("ada")), (1, 1))
        self.assertEqual(self.inbox("ben")[self.other]["unread"], 1)
        for bad in (-1, None, "3", True):
            self.refuses("^through: ", "ben", "ack", ref=self.ref, through=bad)

    def test_the_inbox_has_the_newest_first(self):
        self.assertEqual(list(self.inbox("ben")), [self.ref, self.other])
        with patch("time.time", return_value=1.0):         # equal or odd clocks: the message order still decides within a time
            self.go("cleo", "dm", target="dora", body="a"); self.go("cleo", "dm", target="lead", body="b"); self.go("dora", "dm", target="cleo", body="c")
        self.assertEqual([c["name"] for c in self.go("cleo", "inbox")["conversations"]], ["dora", "lead"])
        got = self.inbox("ben")[self.ref]
        self.assertEqual((got["kind"], got["name"], got["muted"], got["last"]["body"]), ("group", "review", False, "39"))
        self.go("ben", "mute", ref=self.ref)
        self.assertEqual((self.inbox("ben")[self.ref]["muted"], self.unread(), self.inbox("ada")[self.ref]["muted"]), (True, 40, False))
        self.go("ben", "unmute", ref="review")
        self.assertFalse(self.inbox("ben")[self.ref]["muted"])


class Leaving(ChatCase):
    def test_removal_ends_everything_but_the_history(self):
        group, room = self.group("ben"), self.go("ben", "room_create", name="build")["id"]
        self.go("ada", "dm", target="ben", body="old")
        self.go("ada", "group_create", name="more", invite=["ben"])
        self.leaves_team("ben")
        self.assertEqual(self.go("ben", "inbox"), {"conversations": [], "invites": []})
        self.assertEqual(self.go("ada", "members", ref=group)["members"], ["ada"])
        self.assertEqual(self.go("ada", "rooms")["rooms"][0]["count"], 0)
        self.assertEqual(self.bodies("ada", "d3"), ["old"])
        self.leaves_team("ben")         # again is fine

        back = self.go("ada", "dm", target="ben", body="new")       # the ID is on the team again, as somebody new
        self.assertEqual(back["id"], "d3")
        self.assertEqual(self.bodies("ben", "d3"), ["new"])
        self.assertEqual(self.bodies("ada", "d3"), ["old", "new"])
        self.refuses("join it first", "ben", "read", ref=room)

    def test_a_dm_reopens_for_its_pair_and_not_for_somebody_who_is_gone(self):
        self.go("ada", "dm", target="ben", body="old")
        self.leaves_team("ben")
        self.assertEqual(self.go("ada", "send", ref="d1", body="again")["id"], "d1")
        self.assertEqual(self.inbox("ben")["d1"]["unread"], 1)
        self.leaves_team("ben")
        del self.cfg["members"]["ben"]
        self.refuses("ben is not on the team", "ada", "send", ref="d1", body="x")
        self.assertEqual(self.bodies("ada", "ben"), ["old", "again"])

    def test_the_last_member_takes_the_invitations_along(self):
        self.go("ada", "group_create", name="review", invite=["ben"])
        self.leaves_team("ada")
        self.assertEqual(self.go("ben", "inbox")["invites"], [])


class Storage(ChatCase):
    def test_the_tables_come_with_the_first_use_and_the_version_stays(self):
        def tables():
            with eng.data() as db:
                return col(db, "SELECT name FROM main.sqlite_master WHERE name LIKE 'chat%' AND sql IS NOT NULL"), col(db, "PRAGMA user_version")
        self.assertEqual(tables(), ([], [7]))
        self.go("ada", "inbox")
        first = tables()
        self.go("ada", "dm", target="ben", body="x")
        self.assertEqual(tables(), first)
        self.assertEqual((len(first[0]), first[1]), (7, [7]))

    def test_a_viewer_can_read_from_the_private_copy(self):
        self.go("ada", "dm", target="ben", body="x")
        before = self.dump()
        with snapshot_db(self.team, None) as db:
            self.assertEqual(chat.run(db, self.cfg, "ben", "inbox")["conversations"][0]["unread"], 1)
        self.assertEqual(self.dump(), before)

    def test_the_caller_commits(self):
        with self.assertRaises(ZeroDivisionError), eng.data() as db:
            chat.run(db, self.cfg, "ada", "dm", target="ben", body="x")
            1 / 0
        self.assertEqual(self.go("ben", "inbox")["conversations"], [])

    def test_the_database_keeps_the_rules_too(self):
        self.go("ada", "dm", target="ben", body="x", request_id="k"); self.go("ada", "room_create", name="build")
        for sql in ("INSERT INTO chat (kind, low, high) VALUES ('dm', 'ada', 'ben')", "INSERT INTO chat (kind, low, high) VALUES ('dm', 'b', 'a')",
                    "INSERT INTO chat (kind) VALUES ('dm')", "INSERT INTO chat (kind, title) VALUES ('room', 'build')",
                    "INSERT INTO chat (kind, low, high) VALUES ('group', 'a', 'b')", "INSERT INTO chat (kind) VALUES ('other')",
                    "INSERT INTO chat_member (chat, who, joined, since, seen) VALUES (1, 'ada', 0, 0, 0)",
                    "INSERT INTO chat_member (chat, who, joined, since, seen) VALUES (1, 'eve', 0, 5, 4)",
                    "INSERT INTO chat_message (chat, sender, body, at, request) VALUES (1, 'ada', 'y', 0, 'k')",
                    "INSERT INTO chat_message (chat, sender, body, at) VALUES (9, 'ada', 'y', 0)"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError), eng.data() as db:
                db.execute(sql)

    def test_simultaneous_posts_are_all_kept_once(self):
        ref, errors = self.group("ben"), []
        def post(who, op, **kw):
            try:
                for n in range(8):
                    self.go(who, op, body=f"{who} {n}", request_id=str(n), **kw)
            except Exception as error:
                errors.append(error)
        jobs = [threading.Thread(target=post, args=("ada", "send"), kwargs={"ref": ref}) for _ in range(2)]         # the same requests twice
        jobs += [threading.Thread(target=post, args=("ben", "send"), kwargs={"ref": ref}),
                 threading.Thread(target=post, args=("cleo", "dm"), kwargs={"target": "dora"}),
                 threading.Thread(target=post, args=("dora", "dm"), kwargs={"target": "cleo"})]
        for job in jobs:
            job.start()
        for job in jobs:
            job.join(30)
        self.assertEqual(errors, [])
        got = self.bodies("ada", ref)
        self.assertEqual(sorted(got), sorted(f"{who} {n}" for who in ("ada", "ben") for n in range(8)))
        self.assertEqual([b for b in got if b.startswith("ben")], [f"ben {n}" for n in range(8)])
        self.assertEqual(len(self.bodies("cleo", "dora")), 16)

    def test_unknown_operations_and_arguments_are_refused(self):
        self.refuses("no chat operation drop", "ada", "drop")
        self.refuses("chat read: missing", "ada", "read")
        self.refuses("chat inbox: got an unexpected", "ada", "inbox", extra=1)
        self.assertEqual(set(chat.OPERATIONS), {"inbox", "rooms", "read", "members", "dm", "send", "room_create", "group_create", "invite",
                                                "accept", "decline", "join", "leave", "mute", "unmute", "ack"})


class References(unittest.TestCase):
    def test_references_round_trip(self):
        for kind, no, ref in (("dm", 1, "d1"), ("group", 20, "g20"), ("room", 3, "r3")):
            self.assertEqual((rules.ref_of(kind, no), rules.parse_ref(ref)), (ref, (kind, no)))


if __name__ == "__main__":
    unittest.main()
