"""Exercise lead routing and trusted senders with invented assistants."""
from dataclasses import replace
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from test_eng import Case, eng
from agents import lead_input
from domain.assistants import PROFILES, Profile
from domain.notice import notice
from engine.lead_delivery import LeadDelivery
from store import loop_notices
from store.state import read, value
import lead_wake

FOURTH = Profile("fourth", "Fourth", external=True, numbered=True)
DIRECT = Profile("fourth", "Fourth", external=False, numbered=True)
SENDER = lead_input.LeadSender("agents/fourth_input.py", ("--extra",), lambda code, kind, left: f"{code} {kind} {left}")


class Senders(Case):
    def send(self, agent, kind="notice", left=None, **result):
        with patch("subprocess.run", **(result or {"return_value": SimpleNamespace(returncode=0)})) as self.run_cmd:
            return lead_input.send(agent, "fixed line", "lead", kind, left, "/srv/eng/eng.py", "/srv/team")

    def test_each_sender_has_its_exact_command(self):
        head = ["--dir", "/srv/team", "--from", "lead"]
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(lead_input.SENDERS, fourth=SENDER):
            for agent, script, tail in (("codex", "agents/codex_input.py", ["--lead"]),
                                        ("agy", "type_line.py", ["--prompt", ">", "--lead"]),
                                        ("fourth", "agents/fourth_input.py", ["--extra", "--lead"])):
                with self.subTest(agent=agent):
                    self.assertEqual(self.send(agent), "sent")
                    self.run_cmd.assert_called_once_with([sys.executable, "/srv/eng/" + script, *head, *tail],
                                                         input="fixed line", text=True, capture_output=True, timeout=8)

    def test_exit_codes_keep_their_retry_meaning(self):
        for agent, code, kind, left, expected in (
                ("codex", 1, "notice", None, "blocked"), ("codex", 2, "notice", None, "blocked"),
                ("codex", 2, "compact", None, "blocked"), ("codex", 2, "alert", 40, "blocked"),
                ("codex", 2, "alert", 0, "blocked"), ("codex", 2, "alert", None, "unavailable"),
                ("codex", 5, "alert", None, "uncertain"), ("codex", 5, "compact", 40, "uncertain"),
                ("agy", 1, "notice", None, "uncertain"), ("agy", 2, "alert", None, "uncertain"),
                ("agy", 5, "compact", None, "uncertain")):
            with self.subTest(agent=agent, code=code, kind=kind, left=left):
                self.assertEqual(self.send(agent, kind, left, return_value=SimpleNamespace(returncode=code)), expected)
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(lead_input.SENDERS, fourth=SENDER):
            self.assertEqual(self.send("fourth", "alert", 7, return_value=SimpleNamespace(returncode=3)), "3 alert 7")

    def test_a_broken_run_is_uncertain(self):
        for error in (OSError("gone"), subprocess.TimeoutExpired("send", 8)):
            for agent in ("codex", "agy"):
                with self.subTest(agent=agent, error=error):
                    self.assertEqual(self.send(agent, side_effect=error), "uncertain")

    def test_nothing_runs_without_an_external_profile_and_its_own_sender(self):
        for name, profiles, senders in (("no sender", {"fourth": FOURTH}, {}), ("no profile", {}, {"fourth": SENDER}),
                                        ("direct", {"fourth": DIRECT}, {"fourth": SENDER})):
            with self.subTest(name), patch.dict(PROFILES, profiles), patch.dict(lead_input.SENDERS, senders):
                self.assertEqual(self.send("fourth"), "unavailable")
                self.run_cmd.assert_not_called()
        self.assertEqual(self.send(None), "unavailable")
        self.run_cmd.assert_not_called()


class Routing(Case):
    """Two pinned leads and one waiting notice. No command and no pane is real."""

    def setUp(self):
        super().setUp()
        self.pin = ["111", "222"]
        self.agents = {"lead": "fourth"}
        for target, replacement in (("window.server", lambda cfg: self.pin), ("window.seats", lambda cfg: None),
                                    ("lead_wake._observe", self.observe)):
            p = patch(target, replacement)
            p.start()
            self.addCleanup(p.stop)
        p = patch("window.type_line", return_value="could not send Enter")
        self.type_line = p.start()
        self.addCleanup(p.stop)
        p = patch("subprocess.run", return_value=SimpleNamespace(returncode=0))
        self.run_cmd = p.start()
        self.addCleanup(p.stop)
        self.cfg = eng.team()
        self.configure()
        p = patch.object(lead_wake, "_source", replace(lead_wake._source, team=lambda: self.cfg))
        p.start()
        self.addCleanup(p.stop)
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, "tmux", self.pin)
            loop_notices.insert(db, 1000, notice("NOW", "private notice", None, None, "ready", "lead"))

    def configure(self):
        self.cfg["meta"].update(lead=list(self.agents), lead_agents=self.agents,
                                lead_panes={who: f"%{81 + i}" for i, who in enumerate(self.agents)})

    def observe(self, cfg, who, pane, seat, server):
        return {"pin": [self.pin, pane, "333", "444", "s"], "agent": self.agents[who], "state": "idle",
                "pane": pane, "nonempty": True}

    def external_step(self, now=1000):
        with patch("time.time", return_value=now):
            wake = lead_wake.LeadWake
            checks = lead_wake.WakeChecks(wake()._lead_order, wake.waiter_alive, wake.waiting_notices, wake.due,
                                          wake()._record_blocked)
            return lead_wake._external_notice_step(self.cfg, checks, now)

    def state(self, name):
        with eng.data() as db:
            return read(db, name) or {}

    def test_a_fourth_external_lead_uses_its_own_sender(self):
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(lead_input.SENDERS, fourth=SENDER):
            self.assertTrue(self.external_step())
        args = self.run_cmd.call_args[0][0]
        self.assertTrue(args[1].endswith("agents/fourth_input.py"), args)
        self.assertEqual(self.state("lead_wake")["tries"], 1)
        self.type_line.assert_not_called()

    def test_a_missing_sender_is_reported_and_the_next_lead_still_gets_the_notice(self):
        with patch.dict(PROFILES, fourth=FOURTH):
            self.assertFalse(self.external_step())
            self.run_cmd.assert_not_called()
            self.assertEqual(self.state("lead_wake")["blocked_why"], "no trusted lead sender for fourth")
            self.assertFalse(self.state("lead_wake").get("tries"))
            self.assertFalse(self.state("lead_send_active") or self.state("lead_notice_uncertain"))
            self.agents = {"lead": "fourth", "second": "codex"}
            self.configure()
            self.assertTrue(self.external_step())
        self.run_cmd.assert_called_once()
        self.assertTrue(self.run_cmd.call_args[0][0][1].endswith("agents/codex_input.py"))
        self.type_line.assert_not_called()

    def test_compaction_is_refused_without_a_sender(self):
        with patch.dict(PROFILES, fourth=FOURTH):
            self.no("no trusted lead sender for fourth", lead_wake.request_compact, "lead")
            self.assertFalse(self.state("lead_compact_requests"))
            with patch.dict(lead_input.SENDERS, fourth=SENDER):
                self.assertIn("compaction requested", lead_wake.request_compact("lead"))

    def test_an_unknown_assistant_is_never_typed_to(self):
        self.assertFalse(self.external_step())
        seen = self.observe(None, "lead", "%81", None, None)
        self.assertEqual(lead_wake._send_cache_line(self.cfg, "lead", seen, "notice", 2000), "unavailable")
        self.no("no trusted lead sender", lead_wake.request_compact, "lead")
        self.run_cmd.assert_not_called()
        self.type_line.assert_not_called()

    def direct_probes(self):
        probed = []
        io = SimpleNamespace(data=eng.data, server=lambda cfg: self.pin,
                             probe=lambda pane, seat: probed.append(pane) or {"state": "busy"})
        checks = SimpleNamespace(lead_order=lambda cfg, panes: list(panes), waiter_alive=lambda db, now: True,
                                 waiting_notices=lambda db, now: (0, None))
        LeadDelivery(io, checks).step(self.cfg, None, 1000)
        return probed

    def test_the_profile_selects_direct_delivery(self):
        for profile, probed in ((DIRECT, ["%81"]), (FOURTH, [])):
            with self.subTest(external=profile.external), patch.dict(PROFILES, fourth=profile):
                self.assertEqual(self.direct_probes(), probed)
        self.assertEqual(self.direct_probes(), [])          # unknown
        with patch.dict(PROFILES, fourth=DIRECT):
            self.assertFalse(self.external_step())
            seen = self.observe(None, "lead", "%81", None, None)
            self.assertEqual(lead_wake._send_cache_line(self.cfg, "lead", seen, "notice", 2000), "uncertain")
        self.type_line.assert_called_once()
        self.run_cmd.assert_not_called()
        self.cfg["meta"].pop("lead_agents")
        self.assertEqual(self.direct_probes(), ["%81"])     # no setting means Claude
