"""A parked pane owns its pin while a verified background session supplies the readings."""
import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

from test_eng import Case, eng
from agents import session_delivery
from domain.values import ActionKind, FixedLine
from engine import pane
from engine.lead_delivery import LeadDelivery
from engine.lead_policy import pane_obstacle
import lead_wake
import loop


class Continued(Case):
    def setUp(self):
        super().setUp()
        self.root = Path(self.dir, ".claude")
        self.project = self.root / "projects" / "sample"
        self.project.mkdir(parents=True)
        (self.root / "sessions").mkdir()
        self.cfg = eng.team()
        self.cfg["meta"].update(lead_panes={"lead": "%8"}, lead_agents={"lead": "claude"})
        eng.write(self.cfg)
        self.server = ["10", "20"]
        self.born = {pid: [pid, 1] for pid in (30, 40, 50)}
        self.panes = {30: "%8"}
        for hook in (patch.dict(os.environ, HOME=self.dir),
                     patch("loop.process_started", self.born.get),
                     patch("lead_wake.process_started", self.born.get),
                     patch("window.seats", return_value=self.seat),
                     patch("window.server", return_value=self.server),
                     patch("window.input_line", return_value=""),
                     patch("window.tmux", side_effect=self.tmux)):
            hook.start()
            self.addCleanup(hook.stop)
        self.register(30, "old", parkedJobId="job", status="busy", messagingSocketPath="/old.sock")
        self.register(40, "live", kind="bg", jobId="job", messagingSocketPath="/live.sock")
        self.write("live", {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                            "message": {"model": "sample-live", "usage": {"input_tokens": 1234}}})
        self.line = FixedLine(ActionKind.WAKE_LEAD, "lead", program="/example/eng.py", folder=self.dir)

    def seat(self, pid):
        return self.panes.get(pid), 0

    def tmux(self, cfg, *args):
        return "10 20 %8 0" if args[0] == "list-panes" else "30 0 claude 90"

    def register(self, pid, sid, **more):
        record = dict(pid=pid, sessionId=sid, status="idle", statusUpdatedAt=1767225600000, peerProtocol=1)
        (self.root / "sessions" / f"{pid}.json").write_text(json.dumps({**record, **more}))

    def write(self, sid, *records):
        (self.project / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))

    def follow(self, sid, target):
        self.write(sid, {"type": "assistant", "timestamp": "2025-01-01T00:00:00Z",
                         "message": {"model": "sample-old", "usage": {"input_tokens": 9000}}},
                   {"type": "continued-in", "continuedInSessionId": target})

    def seen(self):
        return loop.claude("%8", self.seat)

    def observe(self):
        return lead_wake._observe(self.cfg, "lead", "%8", self.seat, self.server)

    def unknown(self):
        seen = self.seen()
        self.assertEqual(seen["state"], "unknown")
        self.assertFalse(seen["used"])
        self.assertFalse({"session", "model", "cache_ends", "message_channel"} & seen.keys())
        self.assertIsNone(self.observe())
        self.assertEqual(loop.read_lead_context(self.cfg, self.server, self.seat), {})

    def test_direct_job_needs_no_old_transcript_and_preserves_pane_pin(self):
        self.assertEqual(loop.pin(loop.tops(self.seat)["%8"])[0], 30)
        seen = self.seen()
        self.assertEqual((seen["session"], seen["state"], seen["since"]), ("live", "idle", 1767225600))
        self.assertEqual((seen["used"], seen["model"], seen["cache_ends"]), (1234, "sample-live", 1767229200))
        self.assertEqual(seen["_model_identity"][0], 40)
        lead = loop.read_lead_context(self.cfg, self.server, self.seat)["panes"]["lead"]
        self.assertEqual((lead["model"], lead["used"], lead["state"]), ("sample-live", 1234, "idle"))
        self.assertEqual(self.observe()["pin"][-1], "live")
        self.assertIsNone(lead_wake._observe(self.cfg, "lead", "%8", self.seat, ["99", "20"]))

    def test_direct_job_wins_and_never_falls_back_to_old_transcript(self):
        self.follow("old", "other")
        self.register(50, "other", kind="bg", jobId="job-long")
        self.assertEqual(self.seen().get("session"), "live")
        del self.born[50]
        self.register(30, "old", parkedJobId="job-longer")
        self.unknown()

    def test_exact_then_unique_prefix_and_multiple_hops(self):
        self.register(30, "old")
        self.follow("old", "live")
        self.assertEqual(self.seen()["model"], "sample-live")
        self.follow("old", "job-original")
        self.assertEqual(self.seen().get("session"), "live")
        self.register(50, "job-original", kind="bg", jobId="other")
        self.assertEqual(self.seen().get("session"), "job-original")
        self.follow("job-original", "live")
        self.assertEqual(self.seen().get("session"), "live")
        self.follow("live", "job-original")
        self.unknown()

    def test_ambiguous_dead_missing_wrong_kind_and_other_pane_fail_closed(self):
        self.register(50, "other", kind="bg", jobId="job")
        self.unknown()
        del self.born[50]
        self.assertEqual(self.seen().get("session"), "live")
        self.panes[40] = "%7"
        self.unknown()
        del self.panes[40]
        del self.born[40]
        self.unknown()
        self.born[40] = [40, 2]
        self.register(40, "live", kind="other", jobId="job")
        self.unknown()
        self.register(30, "old")
        self.follow("old", "missing")
        self.unknown()

    def test_ambiguous_prefix_and_direct_cycle(self):
        self.register(30, "old")
        self.follow("old", "job-123")
        self.register(50, "other", kind="bg", jobId="job-1")
        self.unknown()
        self.register(30, "old", parkedJobId="job")
        self.register(40, "live", kind="bg", jobId="job", parkedJobId="job")
        self.unknown()

    def test_both_pane_and_background_member_names_block_a_lead(self):
        for pid in (30, 40):
            self.register(30, "old", parkedJobId="job", name="ada" if pid == 30 else "lead")
            self.register(40, "live", kind="bg", jobId="job", name="ada" if pid == 40 else "lead")
            self.assertIsNone(self.observe())
            self.assertTrue(pane_obstacle("%8", self.seen(), {"ada"}))

    def test_member_recheck_rejects_another_owner_and_replacement(self):
        self.register(30, "old", parkedJobId="job", name="ben")
        guard = Mock(seats=lambda cfg: self.seat, look=lambda member, seat: self.seen())
        notice = dict(member="ada", types=ActionKind.NEXT, key="next ada", task=None)
        seen = self.seen()
        with eng.data() as db, patch.object(pane, "_type", return_value=[]) as typed:
            def check():
                return pane._recheck(db, self.cfg, seen, notice, 1, loop._delivery(), guard, None, str)
            self.assertEqual(check(), "pane has ben's session")
            self.born[30] = [30, 2]
            self.assertEqual(check(), [])
            typed.assert_not_called()

    def deliver(self, change=lambda: None):
        seen = self.seen()
        delivered = []
        def send(session, line, claim, project):
            self.assertEqual(project, self.cfg["meta"]["project"])
            self.assertEqual(session["messagingSocketPath"], "/live.sock")
            change()
            claim()
            delivered.append((session["pid"], line))
            return ""
        with patch("agents.claude_socket.send", send), patch("window.type_line") as typed:
            result = lead_wake.deliver_line(self.cfg, "%8", self.line, seen=seen)
            typed.assert_not_called()
        return result, delivered

    def test_only_live_endpoint_and_recheck_both_processes_before_claim(self):
        self.assertEqual(self.deliver(), (None, [(40, self.line)]))
        for pid in (30, 40):
            self.assertEqual(self.deliver(lambda: self.born.update({pid: [pid, 2]})), (session_delivery.CHANGED, []))
        self.assertEqual(self.deliver(lambda: self.register(30, "old", parkedJobId="missing")),
                         (session_delivery.CHANGED, []))
        self.assertEqual(self.deliver(), (session_delivery.CHANGED, []))

    def test_replaced_pane_owner_with_same_live_session_cancels_wake(self):
        seen = self.seen()
        self.born[30] = [30, 2]
        with eng.data() as db, patch("agents.claude_socket.send") as send, patch("window.type_line") as typed:
            delivery = LeadDelivery(lead_wake._delivery_io(), None)
            self.assertEqual(delivery.deliver(db, self.cfg, "lead", "%8", seen, set(), {}, 1),
                             (None, "lead session in %8 changed"))
            self.assertEqual(lead_wake.deliver_line(self.cfg, "%8", self.line, seen=seen), session_delivery.CHANGED)
            send.assert_not_called()
            typed.assert_not_called()

    def test_live_cache_deadline_wakes_idle_lead(self):
        with eng.data() as db:
            loop.value(db, "mode", "live")
            loop.value(db, "tmux", self.server)
        sent = []
        def send(session, line, claim, project):
            self.assertEqual(project, self.cfg["meta"]["project"])
            claim()
            sent.append((session["pid"], line))
            return ""
        now = 1767229200 - 100
        with patch("time.time", return_value=now), patch("agents.claude_socket.send", send):
            self.assertTrue(lead_wake._cache_step(self.cfg, now))
            self.assertFalse(lead_wake._cache_step(self.cfg, now))
        self.assertEqual(sent, [(40, "Run: " + eng.command("notices", "lead"))])

    def test_marker_delivery_uses_live_socket_even_when_parked_appears_idle(self):
        self.register(30, "old", messagingSocketPath="/old.sock")
        self.follow("old", "job-original")
        self.assertEqual(self.deliver(), (None, [(40, self.line)]))
        self.assertEqual(self.deliver(lambda: self.follow("old", "missing")), (session_delivery.CHANGED, []))

    def test_no_live_channel_uses_guarded_pane_only(self):
        self.register(30, "old", parkedJobId="job", messagingSocketPath="/old.sock")
        self.register(40, "live", kind="bg", jobId="job")
        seen = self.seen()
        self.assertNotIn("message_channel", seen)
        with patch("window.type_line", return_value=None) as typed, patch("agents.claude_socket.send", return_value=None) as send:
            self.assertIsNone(lead_wake.deliver_line(self.cfg, "%8", self.line, seen=seen))
            self.assertEqual(send.call_args.args[0]["pid"], 40)
            typed.assert_called_once_with(self.cfg, "%8", self.line, before_enter=None)
            del self.born[40]
            self.assertEqual(lead_wake.deliver_line(self.cfg, "%8", self.line, seen=seen), session_delivery.CHANGED)
            self.assertEqual(typed.call_count, 1)

    def test_invalid_or_conflicting_continuations_are_unknown(self):
        self.register(30, "old")
        for target in ("", None, "../live", "job/other"):
            self.follow("old", target)
            self.unknown()
        self.follow("old", "live")
        other = self.project.with_name("other")
        other.mkdir()
        (other / "old.jsonl").write_text(json.dumps(dict(type="continued-in", continuedInSessionId="other")))
        self.unknown()

    def test_untrusted_registration_or_transcript_cannot_redirect(self):
        self.register(30, "old")
        self.follow("old", "live")
        for file in (self.project / "old.jsonl", self.root / "sessions" / "40.json"):
            file.chmod(0o666)
            self.unknown()
            file.chmod(0o600)

    def test_background_replacement_with_same_session_changes_cache_pin(self):
        before = self.observe()
        self.born[40] = [40, 2]
        self.assertNotEqual(self.observe()["pin"], before["pin"])
        self.register(40, "live", kind="bg", jobId="job", status="waiting")
        self.assertEqual(self.observe()["state"], "waiting")
