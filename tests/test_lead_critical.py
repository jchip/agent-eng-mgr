"""Critical context in whole loop rounds with a private team and synthetic lead observations."""
from unittest.mock import patch

from test_eng import eng
import test_lead_cache_integration as cache
import lead_wake
import loop
from store.state import read, value


class Critical(cache.CacheIntegration):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"] = {}
        cfg["limits"]["lead_compact_percent"] = {"lead": 10}
        eng.write(cfg)
        self.now, self.sent = 1000, []

    def round(self, left, state="idle", result="sent", **changes):
        self.now += 15
        self.seen.update(context_left=left, state=state, **changes)

        def send(agent, line, who, kind, *args, **kwargs):
            if kind == "compact":
                self.sent.append(str(line))
                return result
            return "sent"

        with patch("time.time", return_value=self.now), patch("loop.read_lead_context", return_value={}), \
                patch("loop.signs", return_value=({}, {})), patch("agents.lead_input.send", send):
            loop.one_round()

    def test_limits_by_lead(self):
        cfg = eng.team()
        for limit in (1, 10, 20, 0, 21, True, "10", 5.0, None):
            with self.subTest(limit=limit):
                cfg["limits"]["lead_compact_percent"] = {"lead": limit}
                self.assertEqual(not eng.faults(cfg), type(limit) is int and 1 <= limit <= 20)
        for bad in (10, {"member": 5}):
            cfg["limits"]["lead_compact_percent"] = bad
            self.assertTrue(eng.faults(cfg))

    def test_opt_in_and_active_waiter(self):
        cfg = eng.team()
        del cfg["limits"]["lead_compact_percent"]
        eng.write(cfg)
        self.round(0)
        cfg["limits"]["lead_compact_percent"] = {"lead": 1}
        eng.write(cfg)
        self.round(2)
        with patch("agents.lead_input.available", return_value=False):
            self.round(1)
        with patch.object(lead_wake.LeadWake, "waiter_alive", return_value=True):
            self.round(1)
        self.assertEqual(self.sent, [])
        self.round(1)
        self.assertEqual(self.sent, ["/compact"])

    def test_first_idle_then_only_after_recovery(self):
        self.round(20, "busy")
        with eng.data() as db:
            self.assertEqual(lead_wake.LeadWake.status(db, self.now)["low_context"], {"lead": 20})
        self.round(10, "busy")
        self.round(9, "waiting")
        self.round(None)
        self.round(11)
        self.assertEqual(self.sent, [])
        self.round(10)
        self.assertEqual(self.sent, ["/compact"])
        for left in (None, 0, 24, 7):
            self.round(left)
        self.assertEqual(self.sent, ["/compact"])
        self.round(25)
        self.round(0)
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_busy_to_idle_precedes_the_warning_wake(self):
        self.round(8, "busy")
        self.assertEqual(self.sent, [])
        self.round(8)
        self.assertEqual(self.sent, ["/compact"])
        with eng.data() as db:
            self.assertFalse(read(db, "lead_wake"))

    def test_blocked_can_retry_only_with_current_proof(self):
        self.round(7, result="blocked", session="first")
        self.round(5, session=None)
        self.assertEqual(self.sent, ["/compact"])
        self.round(5, session="first")
        self.round(2)
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_blocked_attempt_needs_fresh_proof_and_uncertain_is_final(self):
        self.round(5, result="blocked")
        self.round(5, "busy")
        self.round(None)
        self.round(12)
        self.round(50)
        self.assertEqual(self.sent, ["/compact"])
        self.round(5, result="uncertain")
        self.round(5)
        self.round(50)
        self.round(5)
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_manual_request_has_priority_and_counts_for_the_episode(self):
        self.round(6, "busy")
        with patch("time.time", return_value=self.now):
            lead_wake.request_compact("lead")
        self.round(16)
        self.assertEqual(self.sent, ["/compact"])
        self.round(5)
        self.assertEqual(self.sent, ["/compact"])

    def test_a_new_session_starts_its_own_episode(self):
        self.round(5, session="first")
        self.round(4, session=None)
        self.round(3, session="first")
        self.assertEqual(self.sent, ["/compact"])
        self.round(2, session="second")
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_critical_reading_and_identity_rechecked_at_claim_and_delivery(self):
        for change in (dict(context_left=11), dict(context_left=None), dict(context_left=True), dict(state="busy"),
                       dict(pin=[*self.identity[:-1], "other"]), dict(pin=[self.pin, "%82", *self.identity[2:]], pane="%82"),
                       dict(session="other")):
            for count in (1, 2):
                with self.subTest(change=change, count=count):
                    reading = dict(self.seen, context_left=1, session="first")
                    changed = dict(reading, **change)
                    with patch("lead_wake._observe", side_effect=[reading] * count + [changed] * 5):
                        self.round(1)
                    self.assertEqual(self.sent, [])
        self.round(1, session="first")
        self.assertEqual(self.sent, ["/compact"])

    def test_uncertain_notice_and_dead_compact_sender_hold_automatic_sends(self):
        with eng.data() as db:
            value(db, "lead_notice_uncertain", {"who": "lead"})
        self.round(1)
        self.assertEqual(self.sent, [])
        with eng.data() as db:
            value(db, "lead_notice_uncertain", {})
            value(db, "lead_send_active", {"kind": "compact", "who": "lead", "pid": 999999999})
            value(db, "lead_compact_requests", {"lead": dict(status="sending", pin=self.identity, at=self.now)})
        self.round(1)
        self.assertEqual(self.sent, [])


for name in dir(cache.CacheIntegration):
    if name.startswith("test_"):
        setattr(Critical, name, None)
