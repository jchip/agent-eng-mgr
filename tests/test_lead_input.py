"""Exercise lead routing and trusted senders with invented assistants."""
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_eng import Case, eng
from agents import adapters, lead_input
from domain.assistants import PROFILES, Profile
from domain.notice import notice
from domain.values import ActionKind, FixedLine
from engine.lead_delivery import LeadDelivery
from store import loop_notices
from store.state import read, value
import lead_wake

FOURTH = Profile("fourth", "Fourth", external=True, numbered=True)
DIRECT = Profile("fourth", "Fourth", external=False, numbered=True)
SENDER = adapters.LeadSender("agents/fourth_input.py", ("--extra",), lambda code, kind, left: "blocked")
FOURTH_READER = adapters.Adapter(FOURTH, lambda tmux, cfg, pane: {"state": "idle"}, lambda screen, width: True)
FOURTH_ADAPTER = replace(FOURTH_READER, lead_sender=SENDER)
PROGRAM, FOLDER = "/srv/eng/eng.py", "/srv/team"
NOTICE = FixedLine(ActionKind.WAKE_LEAD, "lead", program=PROGRAM, folder=FOLDER)


class Senders(Case):
    def send(self, agent, kind="notice", left=None, *, line=NOTICE, log=None, **result):
        with patch("subprocess.run", **(result or {"return_value": SimpleNamespace(returncode=0)})) as self.run_cmd:
            options = {"log": log} if log is not None else {}
            return lead_input.send(agent, line, "lead", kind, left, PROGRAM, FOLDER, **options)

    def test_each_sender_has_its_exact_command(self):
        head = ["--dir", FOLDER, "--from", "lead"]
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(adapters.ADAPTERS, fourth=FOURTH_ADAPTER):
            for agent, script, tail in (("codex", "agents/codex_input.py", ["--lead"]),
                                        ("agy", "type_line.py", ["--prompt", ">", "--lead"]),
                                        ("fourth", "agents/fourth_input.py", ["--extra", "--lead"])):
                with self.subTest(agent=agent):
                    self.assertEqual(self.send(agent), "sent")
                    self.assertTrue(lead_input.available(agent))
                    self.run_cmd.assert_called_once_with([sys.executable, "/srv/eng/" + script, *head, *tail],
                                                         input=str(NOTICE), text=True, capture_output=True,
                                                         timeout=12 if agent == "codex" else 8)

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
        failure = Mock(return_value="blocked")
        fourth = replace(FOURTH_ADAPTER, lead_sender=replace(SENDER, failure=failure))
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(adapters.ADAPTERS, fourth=fourth):
            self.assertEqual(self.send("fourth", "alert", 7, return_value=SimpleNamespace(returncode=3)), "blocked")
        failure.assert_called_once_with(3, "alert", 7)

    def test_a_broken_run_is_uncertain(self):
        for error in (OSError("gone"), subprocess.TimeoutExpired("send", 8)):
            for agent in ("codex", "agy"):
                with self.subTest(agent=agent, error=error):
                    self.assertEqual(self.send(agent, side_effect=error), "uncertain")

    def test_log_uses_only_validated_route_or_stage(self):
        cases = (
            (0, "queued\n", "", "sent route=queued"), (0, "typed\n", "", "sent route=typed"),
            (0, "private output", "", "sent route=unknown"),
            (2, "private output", "before-paste\n", "blocked stage=before-paste"),
            (5, "private output", "before-enter\n", "uncertain stage=before-enter"),
            (5, "private output", "before-enter\nprivate detail\n", "uncertain stage=unknown"),
        )
        for code, stdout, stderr, expected in cases:
            with self.subTest(expected=expected):
                log = Mock()
                result = subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)
                self.assertEqual(self.send("codex", log=log, return_value=result), expected.split()[0])
                log.assert_called_once_with(f"LEAD-DELIVERY lead kind=notice adapter=codex outcome={expected}")

    def test_parent_timeout_logs_uncertainty_without_subprocess_details(self):
        for agent, limit in (("codex", 12), ("agy", 8)):
            with self.subTest(agent=agent):
                log = Mock()
                failure = subprocess.TimeoutExpired("private command", limit, output="private output", stderr="private error")
                self.assertEqual(self.send(agent, log=log, side_effect=failure), "uncertain")
                self.assertEqual(self.run_cmd.call_args.kwargs["timeout"], limit)
                log.assert_called_once_with(f"LEAD-DELIVERY lead kind=notice adapter={agent} outcome=uncertain stage=timeout")

    def test_failure_to_write_the_log_keeps_the_delivery_outcome(self):
        log = Mock(side_effect=OSError("log unavailable"))
        for code, expected in ((0, "sent"), (2, "blocked"), (5, "uncertain")):
            with self.subTest(expected=expected):
                result = subprocess.CompletedProcess([], code, stdout="typed\n", stderr="")
                self.assertEqual(self.send("codex", log=log, return_value=result), expected)

    def test_nothing_runs_without_an_external_profile_and_its_own_sender(self):
        for name, profiles, registered in (
                ("no sender", {"fourth": FOURTH}, {"fourth": FOURTH_READER}),
                ("no profile", {}, {"fourth": FOURTH_ADAPTER}),
                ("no adapter", {"fourth": FOURTH}, {}),
                ("direct with sender", {"fourth": DIRECT}, {"fourth": adapters.Adapter(DIRECT, lead_sender=SENDER)}),
                ("mismatched profile", {"fourth": DIRECT}, {"fourth": FOURTH_ADAPTER}),
                ("no probe", {"fourth": FOURTH}, {"fourth": replace(FOURTH_ADAPTER, probe=None)}),
                ("no nonempty check", {"fourth": FOURTH}, {"fourth": replace(FOURTH_ADAPTER, screen_nonempty=None)})):
            with self.subTest(name), patch.dict(PROFILES, profiles), patch.dict(adapters.ADAPTERS, registered):
                self.assertFalse(lead_input.available("fourth"))
                self.assertEqual(self.send("fourth"), "unavailable")
                self.run_cmd.assert_not_called()
        for agent in (None, [], "claude"):
            self.assertEqual(self.send(agent), "unavailable")
            self.run_cmd.assert_not_called()
        self.assertTrue(lead_input.available("claude"))
        self.assertFalse(lead_input.available(None))

    def test_malformed_senders_cannot_run(self):
        for sender in ("agents/fourth_input.py", replace(SENDER, script=""), replace(SENDER, script="/tmp/input.py"),
                       replace(SENDER, script="../input.py"), replace(SENDER, options="--extra"),
                       replace(SENDER, options=(None,)), replace(SENDER, failure=None)):
            with self.subTest(sender=sender), patch.dict(PROFILES, fourth=FOURTH), \
                    patch.dict(adapters.ADAPTERS, fourth=replace(FOURTH_ADAPTER, lead_sender=sender)):
                self.assertFalse(lead_input.available("fourth"))
                self.assertEqual(self.send("fourth"), "unavailable")
                self.run_cmd.assert_not_called()

    def test_only_an_actual_fixed_line_can_cross_the_sender_boundary(self):
        for line in ("a draft", str(NOTICE), Mock(spec=FixedLine)):
            with self.subTest(line=line), self.assertRaisesRegex(TypeError, "fixed line"):
                self.send("codex", line=line)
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
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(adapters.ADAPTERS, fourth=FOURTH_ADAPTER):
            self.assertTrue(self.external_step())
        args = self.run_cmd.call_args[0][0]
        self.assertTrue(args[1].endswith("agents/fourth_input.py"), args)
        self.assertEqual(self.state("lead_wake")["tries"], 1)
        self.type_line.assert_not_called()

    def test_a_wake_of_an_external_lead_joins_what_follows_within_90_seconds(self):
        self.agents = {"lead": "codex"}
        self.configure()
        self.assertTrue(self.external_step())
        with eng.data() as db:
            shown = [dict(n) for n in loop_notices.unread(db, live=True)]
        lead_wake.LeadWake.mark_read(shown)
        with eng.data() as db:
            loop_notices.insert(db, 1010, notice("NOW", "another", None, None, "ready", "lead"))
        self.assertFalse(self.external_step(now=1089))
        self.assertTrue(self.external_step(now=1090))

    def test_external_notice_logs_the_stage_and_keeps_its_no_retry_claim(self):
        self.agents = {"lead": "codex"}
        self.configure()
        self.run_cmd.return_value = subprocess.CompletedProcess([], 5, stdout="private adapter text", stderr="before-enter\n")
        self.assertTrue(self.external_step())
        self.assertEqual(self.state("lead_notice_uncertain"), {"who": "lead"})
        self.assertFalse(self.external_step(now=2000))
        self.run_cmd.assert_called_once()
        log = Path(self.team, "loop.log").read_text()
        self.assertIn("LEAD-DELIVERY lead kind=notice adapter=codex outcome=uncertain stage=before-enter", log)
        for detail in ("private adapter text", "private notice", "Run: ", self.team):
            self.assertNotIn(detail, log)

    def test_invalid_failure_classification_clears_the_claim_and_prevents_retry(self):
        class Unhashable(str):
            __hash__ = None

        self.run_cmd.return_value = SimpleNamespace(returncode=1)
        with patch.dict(PROFILES, fourth=FOURTH):
            for result in ({"side_effect": RuntimeError("classification failed")}, {"return_value": "blokced"},
                           {"return_value": None}, {"return_value": []}, {"return_value": Unhashable("blocked")},
                           {"return_value": "sent"}):
                failure = Mock(**result)
                fourth = replace(FOURTH_ADAPTER, lead_sender=replace(SENDER, failure=failure))
                with self.subTest(result=result), patch.dict(adapters.ADAPTERS, fourth=fourth):
                    with eng.data() as db:
                        for key in ("lead_send_active", "lead_notice_uncertain", "lead_wake"):
                            value(db, key, {})
                    self.run_cmd.reset_mock()
                    self.assertTrue(self.external_step())
                    self.assertEqual(self.state("lead_send_active"), {})
                    self.assertEqual(self.state("lead_notice_uncertain"), {"who": "lead"})
                    self.assertFalse(self.state("lead_wake").get("tries"))
                    self.assertFalse(self.external_step(now=2000))
                    self.run_cmd.assert_called_once()

    def test_a_missing_sender_is_reported_and_the_next_lead_still_gets_the_notice(self):
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(adapters.ADAPTERS, fourth=FOURTH_READER):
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
        with patch.dict(PROFILES, fourth=FOURTH), patch.dict(adapters.ADAPTERS, fourth=FOURTH_READER):
            self.no("no trusted lead sender for fourth", lead_wake.request_compact, "lead")
            self.assertFalse(self.state("lead_compact_requests"))
            with patch.dict(adapters.ADAPTERS, fourth=FOURTH_ADAPTER):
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
