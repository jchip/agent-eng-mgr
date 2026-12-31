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

    def request(self):
        with eng.data() as db:
            return (read(db, "lead_compact_requests") or {}).get("lead", {})

    def ask(self):
        with patch("time.time", return_value=self.now):
            lead_wake.request_compact("lead")

    def warning(self):
        with eng.data() as db:
            return db.execute("SELECT text FROM notice WHERE key LIKE 'lead context %' ORDER BY id DESC").fetchone()[0]

    def test_a_low_busy_period_longer_than_any_lifetime_still_compacts_at_idle(self):
        self.round(8, "busy", session="first")
        self.now += 3 * 3600
        self.round(7, "busy", session="first")
        self.assertEqual(self.request()["status"], "pending")
        self.round(6, session="first")
        self.assertEqual(self.sent, ["/compact"])
        self.round(6, session="first")
        self.assertEqual((self.sent, self.request()["status"]), (["/compact"], "done"))

    def test_an_automatic_intent_waits_for_a_cache_that_lives(self):
        self.round(8, "busy", session="first")
        self.now += 3600
        for ends in (self.now - 60, self.now + 15 + 10):
            self.round(6, session="first", cache_ends=ends)
            self.assertEqual((self.sent, self.request()["status"]), ([], "pending"))
        self.round(6, "busy", session="first", cache_ends=self.now + 300)
        self.round(6, session="first")
        self.assertEqual(self.sent, ["/compact"])

    def test_a_manual_request_keeps_its_own_lifetime(self):
        for opted in (False, True):
            with self.subTest(opted=opted):
                cfg = eng.team()
                cfg["limits"]["lead_compact_percent"] = {"lead": 10} if opted else {}
                eng.write(cfg)
                self.round(50, "busy", session="first")
                self.round(8, "busy", session="first")
                self.ask()
                asked = self.request()["at"]
                self.round(8, "busy", session="first")
                self.assertEqual((self.request()["at"], self.request().get("automatic")), (asked, None))
                self.now = asked + 1800 - 10 - 15
                self.round(8, session="first")          # 10 seconds are left
                self.assertEqual((self.sent, self.request()["status"]), ([], "expired"))
                self.round(8, session="first")          # only an opted-in lead goes on, by a fresh reading
                self.assertEqual(self.sent, ["/compact"] if opted else [])

    def test_a_manual_request_ends_with_the_cache(self):
        self.round(50, "busy", session="first")
        self.ask()
        self.round(50, session="first", cache_ends=self.now + 15 + 10)
        self.assertEqual((self.sent, self.request()["status"]), ([], "expired"))

    def test_opting_out_ends_only_the_automatic_request(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                cfg = eng.team()
                cfg["limits"]["lead_compact_percent"] = {"lead": 10}
                eng.write(cfg)
                self.round(8, "busy", session="first")
                if manual:
                    self.ask()
                cfg["limits"]["lead_compact_percent"] = {}
                eng.write(cfg)
                self.round(8, "busy", session="first")
                self.assertEqual(bool(self.request()), manual)

    def test_each_low_episode_is_queued_again_after_success_and_recovery(self):
        for count in (1, 2, 3):
            self.round(8, "busy", session="first")
            self.assertEqual((self.request()["status"], self.request()["automatic"]), ("pending", True))
            self.assertIn("queued until idle", self.warning())
            self.round(8, session="first")
            self.round(7, "busy", session="first")      # still the same episode
            self.assertEqual((len(self.sent), self.request()["status"]), (count, "done"))
            self.round(60, "busy", session="first")

    def test_an_uncertain_send_stays_fenced_and_the_warning_does_not_promise(self):
        self.round(5, result="uncertain", session="first")
        self.round(60, "busy", session="first")
        self.round(5, "busy", session="first")
        self.assertEqual((self.request()["status"], self.request()["uncertain"]), ("done", True))
        self.assertNotIn("queued", self.warning())
        self.now += 7200
        self.round(5, session="first")
        self.assertEqual(self.sent, ["/compact"])
        self.ask()                                      # an explicit request resumes it
        self.round(5, session="first")
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_a_healthy_request_before_the_next_round_is_deliberate(self):
        for left, low in ((91, False), (25, False), (24, True), (None, True)):
            with self.subTest(left=left):
                self.sent.clear()
                self.round(8, "busy", session="first")
                self.seen.update(context_left=left)     # the assistant compacted by itself, no round has seen it
                self.ask()
                self.assertEqual(self.request()["low_context"], low)
                self.round(91, "busy", session="first")
                self.assertEqual(bool(self.request()), not low)
                self.round(91, session="first")
                self.assertEqual(self.sent, [] if low else ["/compact"])

    def test_a_missing_session_waits_and_another_one_ends_a_request(self):
        self.round(50, "busy", session="first")
        self.ask()
        self.round(50, session=None)
        self.assertEqual((self.sent, self.request()["status"]), ([], "pending"))
        self.round(50, session="second")
        self.assertEqual((self.sent, self.request()), ([], {}))

    def test_queues_pending_auto_while_busy_explains_and_retires_on_recovery(self):
        self.round(8, "busy", session="first")
        with eng.data() as db:
            req = read(db, "lead_compact_requests")["lead"]
            self.assertEqual(req["status"], "pending")
            self.assertTrue(req["automatic"])
            notice_text = db.execute("SELECT text FROM notice WHERE key LIKE 'lead context %'").fetchone()[0]
        self.assertIn("queued until idle", notice_text.lower())

        # Native recovery >= 25 while busy or before idle retires the queued automatic intent.
        self.round(91, "busy", session="first")
        self.round(91, "idle", session="first")
        self.assertEqual(self.sent, [])
        with eng.data() as db:
            self.assertFalse(read(db, "lead_compact_requests"))

    def test_manual_low_context_request_retires_after_blocked_then_recovery_and_healthy_preserved(self):
        self.round(6, "busy", session="first")
        with patch("time.time", return_value=self.now):
            lead_wake.request_compact("lead")
        self.round(6, "idle", result="blocked", session="first")
        self.assertEqual(self.sent, ["/compact"])
        with eng.data() as db:
            self.assertEqual(read(db, "lead_compact_requests")["lead"]["status"], "pending")

        # Codex native recovery from 6 to 91 retires the stale low-context manual request.
        self.round(91, "idle", session="first")
        with eng.data() as db:
            self.assertFalse(read(db, "lead_compact_requests"))

        # Deliberate manual compact at healthy levels is preserved across rounds >= 25.
        with patch("time.time", return_value=self.now):
            lead_wake.request_compact("lead")
        self.round(91, "busy", session="first")
        with eng.data() as db:
            self.assertEqual(read(db, "lead_compact_requests")["lead"]["status"], "pending")
        self.round(91, "idle", session="first")
        self.assertEqual(self.sent, ["/compact", "/compact"])

    def test_retires_stale_low_context_request_between_claim_and_send(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                with eng.data() as db:
                    value(db, "lead_compact_requests", {})
                    value(db, "lead_low_context", {})
                self.sent.clear()
                self.round(6, "busy", session="first")
                if manual:
                    with patch("time.time", return_value=self.now):
                        lead_wake.request_compact("lead")
                low_idle = dict(self.seen, context_left=6, state="idle", session="first")
                recovered = dict(low_idle, context_left=91)
                with patch("lead_wake._observe", side_effect=[low_idle, low_idle, recovered, recovered]):
                    self.round(6, "idle", session="first")
                self.assertEqual(self.sent, [])
                with eng.data() as db:
                    self.assertFalse(read(db, "lead_compact_requests"))


for name in dir(cache.CacheIntegration):
    if name.startswith("test_"):
        setattr(Critical, name, None)
