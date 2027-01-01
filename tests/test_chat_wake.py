"""Focused tests for coalesced inbox wake delivery backed by the real chat service."""
from unittest.mock import patch

from test_eng import Case, eng
from agents import session_delivery
from domain.values import ActionKind, FixedLine
from engine import chat, chat_wake, task_activity
from store import chat as chat_store
from store import chat_eligible
from store.db import transaction
from store.state import value


class ChatWakeRealServiceTests(Case):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.delivered = []
        self.member_states = {"ada": {"state": "idle", "since": 900.0, "used": 0, "session": "s-ada"}}
        self.lead_states = {"lead": {"agent": "codex", "state": "idle", "pin": [["10", "20"], "%0", "1", "2", "codex"]}}
        self.member_outcome = "sent"
        self.lead_outcome = "sent"

        cfg = eng.team()
        cfg["meta"]["lead_panes"] = {"lead": "%0"}
        cfg["meta"]["lead_agents"] = {"lead": "codex"}
        eng.write(cfg)
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", ["10", "20"])
            value(db, "states", dict(self.member_states))

    def _io(self, **overrides):
        base = dict(
            data=eng.data,
            team=eng.team,
            folder=eng.folder,
            program=lambda: "/tmp/eng.py",
            server=lambda cfg: ["10", "20"],
            seats=lambda cfg: lambda pid: ("%1", 0),
            chat_run=chat.run,
            observe_member=lambda m, seat: self.member_states.get(next(
                (k for k, v in eng.team()["members"].items() if v.get("pane") == m.get("pane")), "ada")),
            observe_lead=lambda cfg, who, pane, seat, pin: self.lead_states.get(who),
            deliver_member=lambda cfg, who, seen, line, ready: (
                "blocked" if not ready() else (self.delivered.append(("member", cfg["members"][who]["pane"], line)) or self.member_outcome)
            ),
            deliver_lead=lambda cfg, who, seen, line, ready: (
                "blocked" if not ready() else (self.delivered.append(("lead", who, line)) or self.lead_outcome)
            ),
        )
        base.update(overrides)
        return chat_wake.ChatWakeIO(**base)

    def _step(self, later=0, **overrides):
        self.now += later
        return chat_wake.step(self._io(**overrides), eng.team(), None, self.now)

    def test_no_chat_path_does_not_create_tables(self):
        self.assertEqual(self._step(), [])
        with eng.data() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'chat_member'"
            ).fetchone())

    def test_warning_wakes_once_and_dms_keep_their_own_eligibility(self):
        cfg = eng.team()
        alert = {"key": "command-1", "text": "Still waiting", "task": 5}
        with patch.object(task_activity, "shell_alert", side_effect=lambda db, who, now: alert if who == "ada" else None,
                          create=True):
            self.assertEqual(self._step(), ["ada"])
            self.assertIs(type(self.delivered[0][2]), FixedLine)
            self.assertNotIn(alert["text"], self.delivered[0][2])
            with eng.data() as db:
                self.assertFalse(chat_eligible.has_tables(db))
            alert["text"] = "Wait is longer"
            self.assertEqual(self._step(60), [])

            with eng.data() as db:
                one = chat.run(db, cfg, "ben", "dm", target="ada", body="first")
                two = chat.run(db, cfg, "lead", "dm", target="ada", body="second")
            self.assertEqual(self._step(), ["ada"])
            with eng.data() as db:
                chat.run(db, cfg, "ada", "ack", ref=one["id"], through=one["message_id"])
            self.assertEqual(self._step(), [])
            alert["key"] = "command-2"
            self.assertEqual(self._step(), ["ada"])
            alert = None
            self.assertEqual(self._step(), [])
            with eng.data() as db:
                unread, = [row for row in chat.run(db, cfg, "ada", "inbox")["conversations"] if row["unread"]]
                self.assertEqual(unread["id"], two["id"])

    def test_warning_changed_during_last_delivery_check_is_not_sent(self):
        alert = {"key": "command-1", "text": "Still waiting", "task": None}

        def clear(_db):
            alert.clear()

        look = self.writing(self.member_states, "ada", clear, at=2)
        with patch.object(task_activity, "shell_alert", side_effect=lambda db, who, now: alert if who == "ada" else None,
                          create=True):
            self.assertEqual(self._step(observe_member=look), [])
            self.assertEqual(len(look.calls), 2)
            self.assertEqual(self.delivered, [])
            self.assertEqual(self._step(60), [])

    def test_ack_during_chat_backoff_does_not_repeat_an_existing_warning(self):
        cfg = eng.team()
        alert = {"key": "command", "text": "Still waiting", "task": None}
        with patch.object(task_activity, "shell_alert", side_effect=lambda db, who, now: alert if who == "ada" else None,
                          create=True):
            self.assertEqual(self._step(), ["ada"])
            with eng.data() as db:
                dm = chat.run(db, cfg, "ben", "dm", target="ada", body="check")
            self.assertEqual(self._step(deliver_member=lambda *args: "blocked"), [])
            self.assertEqual(self.wake("ada"), "backoff")
            with eng.data() as db:
                chat.run(db, cfg, "ada", "ack", ref=dm["id"], through=dm["message_id"])
            self.assertEqual(self._step(60), [])

    def test_existing_chat_token_remains_covered(self):
        with eng.data() as db:
            chat.run(db, eng.team(), "ben", "dm", target="ada", body="check")
            value(db, chat_wake.STATE, {"ada": {"token": chat_eligible.token(db, "ada"), "status": "sent"}})
        self.assertEqual(self._step(), [])

    def test_dm_invite_mention_over_100_messages_own_reply_and_partial_ack(self):
        cfg = eng.team()
        with eng.data() as db:
            dm1 = chat.run(db, cfg, "ben", "dm", target="ada", body="hey ada")["message_id"]
            dm2 = chat.run(db, cfg, "ben", "dm", target="ada", body="second")["message_id"]
            rm = chat.run(db, cfg, "lead", "room_create", name="general")["id"]
            chat.run(db, cfg, "ada", "join", ref=rm)
            chat.run(db, cfg, "ben", "join", ref=rm)
            chat.run(db, cfg, "ben", "send", ref=rm, body="ping @ada")
            for i in range(115):
                chat.run(db, cfg, "ben", "send", ref=rm, body=f"noise {i}")
            grp = chat.run(db, cfg, "lead", "group_create", name="review", invite=["ada"])["id"]

        self.assertEqual(self._step(), ["ada"])
        self.assertEqual(len(self.delivered), 1)
        self.assertIs(type(self.delivered[0][2]), FixedLine)

        # Own reply and partial ack (leaving dm2 unread) must NOT rearm.
        with eng.data() as db:
            chat.run(db, cfg, "ada", "dm", target="ben", body="replying myself")
            chat.run(db, cfg, "ada", "ack", ref="d1", through=dm1)
        self.assertEqual(self._step(15), [])

        # Full ack of dm2 changes eligible token; mention >100 messages ago + invite still present.
        with eng.data() as db:
            chat.run(db, cfg, "ada", "ack", ref="d1", through=dm2)
            chat.run(db, cfg, "ada", "accept", ref=grp)
            chat.run(db, cfg, "ada", "mute", ref=rm)
        self.assertEqual(self._step(15), [])

    def test_mid_send_error_is_uncertain_and_blocked_backs_off(self):
        cfg = eng.team()
        with eng.data() as db:
            chat.run(db, cfg, "ada", "dm", target="lead", body="need decision")

        # Mid-send exception marks uncertain and never retries.
        def boom(*args):
            raise RuntimeError("transport crashed")

        self.assertEqual(self._step(deliver_lead=boom), [])
        with eng.data() as db:
            self.assertEqual(value(db, chat_wake.STATE)["lead"]["status"], "uncertain")
        self.assertEqual(self._step(600), [])

        # New message rearms; blocked backs off and retries after delay.
        with eng.data() as db:
            chat.run(db, cfg, "ada", "dm", target="lead", body="follow up")
        self.lead_outcome = "blocked"
        self.assertEqual(self._step(15), [])
        self.assertEqual(self._step(10), [])
        self.lead_outcome = "sent"
        self.assertEqual(self._step(25), ["lead"])

    def test_only_an_error_before_delivery_is_retried(self):
        cfg = eng.team()
        with eng.data() as db:
            chat.run(db, cfg, "ben", "dm", target="ada", body="check")
            chat.run(db, cfg, "ada", "dm", target="lead", body="check")
        for bad, status, later in ((1, "backoff", ["ada", "lead"]), (2, "uncertain", [])):
            with self.subTest(status):
                reads = {}

                def team():        # the settings change at this read, for each recipient
                    who = "lead" if self.wake("ada") != "sending" else "ada"
                    reads[who] = reads.get(who, 0) + 1
                    if reads[who] == bad:
                        raise session_delivery.Changed
                    return eng.team()

                self.assertEqual(self._step(team=team), [])
                self.assertEqual((reads, self.wake("ada"), self.wake("lead")), ({"ada": bad, "lead": bad}, status, status))
                self.assertEqual(self.delivered, [])
                self.assertEqual(self._step(10), [])        # still backing off
                self.assertEqual(self._step(600), later)
                self.delivered.clear()
                with eng.data() as db:        # new messages for the next case
                    chat.run(db, cfg, "ben", "dm", target="ada", body="more")
                    chat.run(db, cfg, "ada", "dm", target="lead", body="more")

    def wake(self, who):
        with eng.data() as db:
            return (value(db, chat_wake.STATE) or {}).get(who, {}).get("status")

    def muted(self, who):
        with eng.data() as db:
            return [r[0] for r in db.execute("SELECT muted FROM chat_member WHERE who = ?", (who,))]

    def writing(self, look, who, act, at=1):
        """An observation during which another writer acts. It fails at once if the caller holds the write lock."""
        calls = []

        def observe(*args):
            calls.append(who)
            if len(calls) == at:
                with transaction(eng.folder(), None, 0) as db:
                    act(db)
            return look[who]
        observe.calls = calls
        return observe

    def test_mute_while_a_member_is_observed_stops_delivery(self):
        cfg = eng.team()
        with eng.data() as db:
            ref = chat.run(db, cfg, "ben", "dm", target="ada", body="check")["id"]
        for at in (1, 2):        # before delivery starts, and at the last check before Enter
            with self.subTest(at):
                look = self.writing(self.member_states, "ada", lambda db: chat.run(db, cfg, "ada", "mute", ref=ref), at)
                self.assertEqual(self._step(600, observe_member=look), [])
                self.assertEqual((len(look.calls), self.muted("ada"), self.wake("ada"), self.delivered), (at, [1], "backoff", []))
                with eng.data() as db:
                    chat.run(db, cfg, "ada", "unmute", ref=ref)
        self.assertEqual(self._step(600), ["ada"])

    def test_mute_while_a_lead_is_observed_stops_delivery(self):
        cfg = eng.team()
        with eng.data() as db:
            ref = chat.run(db, cfg, "ada", "dm", target="lead", body="check")["id"]
        for at, status in ((1, None), (2, "backoff"), (3, "backoff")):        # at 1 nothing is claimed yet
            with self.subTest(at):
                look = self.writing(self.lead_states, "lead", lambda db: chat.run(db, cfg, "lead", "mute", ref=ref), at)
                self.assertEqual(self._step(600, observe_lead=look), [])
                self.assertEqual((len(look.calls), self.muted("lead"), self.wake("lead"), self.delivered), (at, [1], status, []))
                with eng.data() as db:
                    chat.run(db, cfg, "lead", "unmute", ref=ref)
        self.assertEqual(self._step(600), ["lead"])

    def test_config_change_while_a_member_is_observed_stops_delivery(self):
        cfg = eng.team()
        with eng.data() as db:
            chat.run(db, cfg, "ben", "dm", target="ada", body="check")
        changed = eng.team()
        changed["members"]["ada"]["pane"] = "%9"
        look = self.writing(self.member_states, "ada", lambda db: eng.write(changed), at=2)        # the last check before Enter
        self.assertEqual(self._step(observe_member=look), [])
        self.assertEqual((self.wake("ada"), self.delivered), ("backoff", []))

    def test_idle_rotation_and_quota_block_wake(self):
        cfg = eng.team()
        cfg["members"]["ada"]["manage_context"] = True
        eng.write(cfg)
        with eng.data() as db:
            chat.run(db, cfg, "ben", "dm", target="ada", body="hello")
            value(db, "idle_rotation", {"ada": {"phase": "saving"}})
        self.assertEqual(self._step(), [])

        with eng.data() as db:
            value(db, "idle_rotation", {})
        self.member_states["ada"]["quota"] = 0
        with eng.data() as db:
            value(db, "states", dict(self.member_states))
        self.assertEqual(self._step(15), [])
