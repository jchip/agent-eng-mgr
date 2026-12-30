"""Private database checks for lead cache persistence and command dispatch."""
from contextlib import redirect_stdout
import io
import unittest
from unittest.mock import patch

from test_eng import Case, eng
import lead_wake
import window
from store.state import read, value


class CacheIntegration(Case):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["meta"].update(lead_panes={"lead": "%81"}, lead_agents={"lead": "codex"})
        eng.write(cfg)
        self.pin = ["111", "222"]
        self.identity = [self.pin, "%81", "333", "444", "codex"]
        self.seen = {"pin": self.identity, "agent": "codex", "state": "idle", "pane": "%81", "nonempty": True}
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", self.pin)
        for target, replacement in (("window.server", lambda cfg: self.pin),
                                    ("window.seats", lambda cfg: None),
                                    ("lead_wake._observe", lambda *a: dict(self.seen))):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)

    def step(self, now, sender):
        with patch("time.time", return_value=now), patch.object(lead_wake, "_send_cache_line", sender):
            lead_wake._cache_step(eng.team(), now)

    def test_notice_reader_and_sender_reserve_the_same_fence(self):
        import threading
        from domain.notice import notice
        from engine import lead_cache
        from store import loop_notices
        from types import SimpleNamespace
        with eng.data() as db:
            loop_notices.insert(db, 1000, notice("NOW", "example", None, None, "waiting", "lead"))
        checks = SimpleNamespace(waiter_alive=lambda db, now: False,
                                 waiting_notices=lead_wake.LeadWake.waiting_notices, due=lambda state, now: True)
        with lead_wake.notice_session("lead"):
            claim = lead_cache.claim_notice(eng.data, eng.team, window.server, window.seats,
                                            lead_wake._observe, checks, 1000, "lead")
            self.assertIsNone(claim)
        claim = lead_cache.claim_notice(eng.data, eng.team, window.server, window.seats,
                                        lead_wake._observe, checks, 1000, "lead")
        self.assertIsNotNone(claim)
        started, entered = threading.Event(), threading.Event()
        def reader():
            started.set()
            with lead_wake.notice_session("lead"):
                entered.set()
        thread = threading.Thread(target=reader)
        thread.start()
        self.assertTrue(started.wait(1))
        self.assertFalse(entered.wait(0.2))
        with eng.data() as db:
            value(db, "lead_send_active", {})
        self.assertTrue(entered.wait(2))
        thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_live_sender_fences_mode_and_config_then_dead_sender_recovers(self):
        import json
        import os
        import loop
        cfg = eng.team()
        with eng.data() as db:
            value(db, "lead_send_active", {"who": "lead", "kind": "compact", "pid": os.getpid()})
        with self.assertRaises(eng.No):
            loop.mode("lead", "dry")
        with self.assertRaises(eng.No):
            eng.config("lead", json.dumps(cfg))
        with eng.data() as db:
            self.assertEqual(read(db, "mode"), "live")
            value(db, "lead_send_active", {"who": "lead", "kind": "compact", "pid": 999999999})
        self.assertIn("dry", loop.mode("lead", "dry"))
        with eng.data() as db:
            self.assertFalse(read(db, "lead_send_active"))

    def test_agent_configuration_is_validated(self):
        import json
        cfg = eng.team()
        cfg["meta"]["lead_agents"]["lead"] = "other"
        with self.assertRaises(eng.No):
            eng.config("lead", json.dumps(cfg))
        cfg["meta"]["lead_agents"] = {"member": "codex"}
        with self.assertRaises(eng.No):
            eng.config("lead", json.dumps(cfg))

    def test_database_restart_and_unread_notice_do_not_duplicate(self):
        sent = []
        send = lambda cfg, who, seen, kind, expiry: sent.append(kind) or "sent"
        self.step(1000, send)
        self.step(2200, send)
        self.step(2215, send)
        self.assertEqual(sent, ["alert"])
        with eng.data() as db:
            self.assertTrue(read(db, "lead_cache_episodes")["lead"]["alerted"])
            self.assertEqual(lead_wake.LeadWake.waiting_notices(db, 2215)[0], 0)
        self.seen["state"] = "busy"
        self.step(2322, send)
        self.seen["state"] = "idle"
        self.step(2330, send)
        self.step(3530, send)
        self.assertEqual(sent, ["alert", "alert"])

    def test_blocked_alert_retries_with_one_readable_notice(self):
        from store import notices
        self.step(1000, lambda *args: "sent")
        self.step(2200, lambda *args: "blocked")
        self.step(2215, lambda *args: "sent")
        with eng.data() as db:
            pending = notices.unread(db, False)
            cache = [item for item in pending if item["key"].startswith("lead cache ")]
            self.assertEqual(len(cache), 1)
            self.assertIn("aem compact --from lead", cache[0]["text"])

    def test_expired_alert_is_not_shown_by_a_later_manual_read(self):
        self.step(1000, lambda *args: "sent")
        self.step(2200, lambda *args: "sent")
        with patch("time.time", return_value=2800):
            pending = lead_wake.LeadWake.read_notices("lead")
        self.assertFalse(any(item["key"].startswith("lead cache ") for item in pending))

    def test_unverifiable_unknown_usage_is_visible_and_not_retried(self):
        self.seen["context_left"] = None
        calls = []
        send = lambda *args: calls.append("attempt") or "unavailable"
        self.step(1000, send)
        self.step(2200, send)
        self.step(2215, send)
        self.assertEqual(calls, ["attempt"])
        with eng.data() as db:
            status = lead_wake.LeadWake.status(db, 2215)
            self.assertIn("unavailable", status["cache_unavailable"]["lead"])
        self.assertIn("cache alert unavailable", eng.screen(eng.status()))
        import dash
        picture = dash.picture(dash.snapshot(), 120, 30, 2215)
        self.assertIn("cache alert unavailable", "\n".join("".join(t for t, _ in row) for row in picture))
        self.seen["state"] = "busy"
        self.step(2322, send)
        self.seen["state"] = "idle"
        self.step(2330, send)
        with eng.data() as db:
            self.assertEqual(lead_wake.LeadWake.status(db, 2330)["cache_unavailable"], {})

    def test_expired_episode_stays_cold_after_a_lost_pin(self):
        sent = []
        send = lambda cfg, who, seen, kind, expiry: sent.append(kind) or "sent"
        self.step(1000, send)
        with patch.object(lead_wake, "_observe", return_value=None):
            self.step(2199, send)
        self.step(2800, send)
        self.step(2815, send)
        self.assertEqual(sent, [])
        with eng.data() as db:
            self.assertFalse(read(db, "lead_cache_episodes")["lead"]["alerted"])

    def test_claims_are_serialized_in_the_private_database(self):
        import threading
        from engine import lead_cache
        self.step(1000, lambda *args: "sent")
        gate = threading.Barrier(3)
        claims = []
        def claim():
            gate.wait()
            claims.append(lead_cache.claim(eng.data, eng.team, window.server, window.seats,
                                           lead_wake._observe, lambda db, now: False, 2200, "lead", "alert"))
        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        gate.wait()
        for thread in threads:
            thread.join(10)
            self.assertFalse(thread.is_alive())
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_sender_can_open_its_own_team_database(self):
        self.seen["state"] = "busy"
        with patch("time.time", return_value=1000):
            lead_wake.request_compact("lead")
        self.seen["state"] = "idle"
        entered = []
        def send(*args):
            with eng.data() as db:
                entered.append(read(db, "mode"))
            return "sent"
        self.step(1001, send)
        self.assertEqual(entered, ["live"])

    def test_real_simulated_adapters_can_take_the_database_lock(self):
        from dataclasses import replace
        import json
        from pathlib import Path
        from engine import lead_cache
        scripts = Path(self.dir, "eng")
        (scripts / "agents").mkdir(parents=True)
        code = ("import json, os, sqlite3, sys\n"
                "db=sqlite3.connect(os.path.join(sys.argv[sys.argv.index('--dir')+1], 'eng.db'), timeout=1)\n"
                "db.execute('BEGIN IMMEDIATE'); db.rollback(); db.close()\n"
                "open(os.path.join(sys.argv[sys.argv.index('--dir')+1], 'observed.json'), 'w').write("
                "json.dumps({'args':sys.argv[1:], 'input':sys.stdin.read()}))\n"
                "print('typed')\n")
        (scripts / "agents" / "codex_input.py").write_text(code)
        (scripts / "type_line.py").write_text(code)
        for agent in ("codex", "agy"):
            self.seen["agent"] = agent
            self.seen["pin"][-1] = agent
            cfg = eng.team()
            cfg["meta"]["lead_agents"]["lead"] = agent
            eng.write(cfg)
            lead_cache.request(eng.data, eng.team, lead_wake._observe, window.server, window.seats, 1000, "lead")
            claim = lead_cache.claim(eng.data, eng.team, window.server, window.seats, lead_wake._observe,
                                     lambda db, now: False, 1001, "lead", "compact")
            source = replace(lead_wake._configured(), program=lambda: str(scripts / "eng.py"))
            def send(cfg, who, seen, kind, expiry):
                with patch.object(lead_wake, "_configured", return_value=source), \
                        patch.object(lead_wake, "folder", return_value=self.team):
                    return lead_wake._send_cache_line(cfg, who, seen, kind, expiry)
            self.assertEqual(lead_cache.deliver_claim(eng.data, eng.team, window.server, window.seats,
                             lead_wake._observe, send, lambda db, now: False, lambda: 1001, claim), "sent")
            captured = json.loads(Path(self.team, "observed.json").read_text())
            self.assertEqual(captured["input"], "/compact")
            self.assertIn("--lead", captured["args"])
            self.assertEqual(captured["args"][captured["args"].index("--dir") + 1], self.team)
            self.assertEqual(captured["args"][captured["args"].index("--from") + 1], "lead")
            if agent == "agy":
                self.assertIn(">", captured["args"])
            self.assertEqual(send(cfg, "lead", self.seen, "notice", 2000), "sent")
            captured = json.loads(Path(self.team, "observed.json").read_text())
            from domain.values import ActionKind, FixedLine
            expected = FixedLine(ActionKind.WAKE_LEAD, "lead", program=str(scripts / "eng.py"), folder=self.team)
            self.assertEqual(captured["input"], expected)
            log = Path(self.team, "loop.log").read_text()
            self.assertIn(f"LEAD-DELIVERY lead kind=notice adapter={agent} outcome=sent route=typed", log)

    def test_no_ordinary_notice_send_in_the_alert_round(self):
        self.step(1000, lambda *args: "sent")
        with patch("time.time", return_value=2200), \
                patch.object(lead_wake, "_send_cache_line", return_value="sent"), \
                patch.object(lead_wake, "_external_notice_step") as ordinary:
            self.assertTrue(lead_wake.LeadWake().step(eng.team(), None, 2200))
            ordinary.assert_not_called()

    def test_no_ordinary_notice_send_in_the_compaction_round(self):
        self.seen["state"] = "busy"
        with patch("time.time", return_value=1000):
            lead_wake.request_compact("lead")
        self.seen["state"] = "idle"
        with patch("time.time", return_value=1001), \
                patch.object(lead_wake, "_send_cache_line", return_value="sent"), \
                patch.object(lead_wake, "_external_notice_step") as ordinary:
            self.assertTrue(lead_wake.LeadWake().step(eng.team(), None, 1001))
            ordinary.assert_not_called()

    def test_cli_request_when_busy_sends_once_when_idle(self):
        self.seen["state"] = "busy"
        out = io.StringIO()
        with patch("time.time", return_value=1000), redirect_stdout(out):
            eng.main(["compact", "--from", "lead"])
        self.assertIn("requested", out.getvalue())
        sent = []
        send = lambda cfg, who, seen, kind, expiry: sent.append(kind) or "sent"
        self.step(1001, send)
        self.assertEqual(sent, [])
        self.seen["state"] = "idle"
        self.step(1002, send)
        self.step(1003, send)
        self.assertEqual(sent, ["compact"])


if __name__ == "__main__":
    unittest.main()
