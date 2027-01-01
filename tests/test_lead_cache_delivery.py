"""Exercise lead-cache decisions using only in-memory private fixtures."""
from contextlib import contextmanager
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from domain.errors import No
from engine import lead_cache, lead_cache_observation, lead_low_context, lead_reset_state


class LeadCacheDelivery(unittest.TestCase):
    def setUp(self):
        self.cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%1"},
                             "lead_agents": {"lead": "codex"}}, "members": {}}
        self.db = {"mode": "live", "tmux": ["10", "20"]}
        self.pin = [["10", "20"], "%1", "12", "13", "codex"]
        self.seen = {"agent": "codex", "pin": self.pin, "pane": "%1", "state": "idle", "nonempty": True}
        self.t = 1000
        self.calls = []
        read = lambda db, name: copy.deepcopy(db.get(name))
        self.patches = [patch.object(module, name, fake) for module in (lead_cache, lead_cache_observation, lead_low_context, lead_reset_state)
                        for name, fake in (("read", read), ("value", self.value))] + [patch("store.notices.retire_key")]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def value(db, name, val):
        db[name] = copy.deepcopy(val)

    @contextmanager
    def data(self):
        yield self.db

    def team(self):
        return copy.deepcopy(self.cfg)

    def server(self, cfg):
        return ["10", "20"]

    def seats(self, cfg):
        return None

    def observe(self, cfg, who, pane, seats, server):
        return copy.deepcopy(self.seen)

    def sender(self, cfg, who, seen, kind, expiry):
        self.calls.append((who, kind))
        return "sent"

    def claim(self, kind):
        return lead_cache.claim(self.data, self.team, self.server, self.seats, self.observe,
                                lambda db, now: False, self.t, "lead", kind)

    def deliver(self, claim, sender=None):
        return lead_cache.deliver_claim(self.data, self.team, self.server, self.seats, self.observe,
                                        sender or self.sender, lambda db, now: False, lambda: self.t, claim)

    def round(self):
        lead_cache.observe_round(self.data, self.cfg, self.server, self.seats, self.observe, self.t)

    def test_episode_persists_and_rearms_on_activity(self):
        self.round()
        self.t += 1200
        claim = self.claim("alert")
        with patch("store.loop_notices.insert") as insert:
            self.assertEqual(self.deliver(claim), "sent")
            self.assertEqual(insert.call_count, 1)
        self.round()
        self.assertIsNone(self.claim("alert"))
        self.t += 121
        self.seen["state"] = "busy"
        self.round()
        self.t += 5
        self.seen["state"] = "idle"
        self.round()
        self.t += 1200
        self.assertIsNotNone(self.claim("alert"))

    def test_regular_notice_response_restarts_the_age_and_rearms(self):
        self.round()
        self.db["lead_cache_episodes"]["lead"]["alerted"] = True
        lead_cache.mark_wake(self.db, "lead", self.t)
        self.t += 15
        self.seen["state"] = "busy"
        self.round()
        self.t += 120
        self.seen["state"] = "idle"
        self.round()
        self.t += 1199
        self.assertIsNone(self.claim("alert"))
        self.t += 1
        self.assertIsNotNone(self.claim("alert"))

    def test_the_ping_response_does_not_rearm_the_alert(self):
        self.seen["context_left"] = 80
        self.round()
        self.t += 1200
        with patch("store.loop_notices.insert"):
            self.deliver(self.claim("alert"))
        self.t += 15
        self.seen["state"] = "busy"
        self.round()
        self.t += 300
        self.seen.update(state="idle", context_left=79)
        self.round()
        self.t += 1200
        self.assertIsNone(self.claim("alert"))

    def test_missed_busy_turn_rearms_when_context_changes(self):
        self.seen["context_left"] = 80
        self.round()
        self.t += 1200
        claim = self.claim("alert")
        with patch("store.loop_notices.insert"):
            self.deliver(claim)
        self.t += 31
        self.seen["context_left"] = 79
        self.round()
        self.t += 1200
        self.assertIsNotNone(self.claim("alert"))

    def test_earlier_observed_cache_end_sets_the_alert_window(self):
        self.seen["agent"] = "claude"
        self.seen["cache_ends"] = self.t + 300
        self.round()
        self.assertIsNotNone(self.claim("alert"))

    def test_busy_request_waits_for_idle_and_sends_once(self):
        self.seen["state"] = "busy"
        lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
        self.assertIsNone(self.claim("compact"))
        self.seen["state"] = "idle"
        self.t += 2
        claim = self.claim("compact")
        self.assertEqual(self.deliver(claim), "sent")
        self.assertEqual(self.calls, [("lead", "compact")])
        self.assertIsNone(self.claim("compact"))

    def test_nonlead_and_unverified_request_refused(self):
        with self.assertRaises(No):
            lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "member")
        self.seen["state"] = "waiting"
        with self.assertRaises(No):
            lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")

    def test_changed_pin_mode_and_expiry_do_not_send(self):
        for change in ("pin", "mode", "expiry", "earlier_cache", "activity"):
            with self.subTest(change=change):
                self.db = {"mode": "live", "tmux": ["10", "20"]}
                self.seen["pin"] = copy.deepcopy(self.pin)
                self.t = 1000
                lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
                claim = self.claim("compact")
                if change == "pin":
                    self.seen["pin"] = ["different"]
                elif change == "mode":
                    self.db["mode"] = "dry"
                elif change == "expiry":
                    self.t += 1800
                elif change == "earlier_cache":
                    self.seen["cache_ends"] = self.t
                else:
                    self.seen["context_left"] = 79
                self.assertEqual(self.deliver(claim), "blocked")
                self.seen.pop("cache_ends", None)
                self.seen.pop("context_left", None)
                self.assertEqual(self.calls, [])

    def test_recovery_keeps_attempted_compaction_from_repeating(self):
        lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
        self.assertIsNotNone(self.claim("compact"))
        lead_cache.recover(self.data, lambda pid: False)
        self.assertEqual(self.db["lead_compact_requests"]["lead"]["status"], "done")
        self.assertFalse(self.db["lead_send_active"])
        self.assertIsNone(self.claim("compact"))

    def test_new_explicit_request_recovers_an_interrupted_sender(self):
        lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
        self.assertIsNotNone(self.claim("compact"))
        self.db["lead_send_active"]["pid"] = 999999999
        self.t += 1
        lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
        self.assertEqual(self.db["lead_compact_requests"]["lead"]["status"], "pending")

    def test_waiting_empty_and_concurrent_notice_prevent_alert(self):
        self.round()
        self.t += 1200
        for state, nonempty, active in (("waiting", True, False), ("idle", False, False),
                                         ("idle", True, True)):
            with self.subTest(state=state, nonempty=nonempty, active=active):
                self.seen.update(state=state, nonempty=nonempty)
                self.db["lead_send_active"] = {"kind": "notice"} if active else {}
                self.assertIsNone(self.claim("alert"))

    def test_blocked_may_retry_uncertain_may_not(self):
        lead_cache.request(self.data, self.team, self.observe, self.server, self.seats, self.t, "lead")
        claim = self.claim("compact")
        self.assertEqual(self.deliver(claim, lambda *args: "blocked"), "blocked")
        claim = self.claim("compact")
        self.assertEqual(self.deliver(claim, lambda *args: "uncertain"), "uncertain")
        self.assertIsNone(self.claim("compact"))


if __name__ == "__main__":
    unittest.main()


class AdapterInvocation(unittest.TestCase):
    def test_only_fixed_lines_reach_the_specified_adapters(self):
        import lead_wake
        from types import SimpleNamespace
        source = SimpleNamespace(program=lambda: "/tmp/eng/eng.py", log=lambda at, text: None)
        for agent, kind, script, expected in (("codex", "compact", "codex_input.py", "/compact"),
                                               ("agy", "compact", "type_line.py", "/compact"),
                                               ("codex", "notice", "codex_input.py", "notices"),
                                               ("agy", "notice", "type_line.py", "notices")):
            with self.subTest(agent=agent, kind=kind), patch.object(lead_wake, "_configured", return_value=source), \
                    patch.object(lead_wake, "folder", return_value="/tmp/team"), \
                    patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
                result = lead_wake._send_cache_line({}, "lead", {"agent": agent}, kind, 9999)
                self.assertEqual(result, "sent")
                args, kwargs = run.call_args
                self.assertTrue(args[0][1].endswith(script))
                self.assertIn("--lead", args[0])
                self.assertIn(expected, kwargs["input"])
                if agent == "agy":
                    self.assertEqual(args[0][-3:], ["--prompt", ">", "--lead"])

    def test_agy_failure_is_ambiguous_and_not_retried(self):
        import lead_wake
        from types import SimpleNamespace
        source = SimpleNamespace(program=lambda: "/tmp/eng/eng.py", log=lambda at, text: None)
        with patch.object(lead_wake, "_configured", return_value=source), \
                patch.object(lead_wake, "folder", return_value="/tmp/team"), \
                patch("subprocess.run", return_value=SimpleNamespace(returncode=2)):
            self.assertEqual(lead_wake._send_cache_line({}, "lead", {"agent": "agy"}, "compact", 9999), "uncertain")

    def test_claude_failures_after_typing_are_not_retried(self):
        import lead_wake
        from types import SimpleNamespace
        source = SimpleNamespace(program=lambda: "/tmp/eng/eng.py")
        seen = {"agent": "claude", "pane": "%1", "pin": ["pin"]}
        for why, expected in (("a text stands in its input line", "blocked"),
                              ("could not send Enter", "uncertain"),
                              ("the typed line doesn't stand there as it should", "uncertain")):
            with self.subTest(why=why), patch.object(lead_wake, "_configured", return_value=source), \
                    patch.object(lead_wake, "folder", return_value="/tmp/team"), \
                    patch("window.type_line", return_value=why):
                self.assertEqual(lead_wake._send_cache_line({}, "lead", seen, "compact", 9999), expected)
