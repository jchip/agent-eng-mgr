"""Observation dispatch on synthetic, pinned pane captures."""

import ast
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_eng
from agents import adapters, agy, codex, lead_input
from domain.assistants import PROFILES, Profile
from domain.errors import ValidationError
from domain.values import ActionKind, FixedLine
from engine import lead_delivery, team_observation
import lead_wake
import loop


class AssistantAdapters(unittest.TestCase):
    def setUp(self):
        self.server = ["10", "20"]
        self.pane = "%1"
        self.listed = "10 20 %1 0\n"
        self.where = "30 0 /bin/sample 80"
        self.screen = "sample: idle"
        self.seat = object()
        self.cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": self.pane}},
                    "members": {"member": {"name": "Member", "pane": self.pane}}}
        self.member = self.cfg["members"]["member"]
        self.routes = self.cfg["meta"]["lead_agents"] = {}
        self.session = Mock(return_value={"state": "idle", "session": "s", "name": "lead", "used": 5})
        self.started = Mock(return_value="birth")
        for target, value in (
                ("loop._source", SimpleNamespace(team=lambda: self.cfg)),
                ("loop.claude", self.session),
                ("lead_wake._source", SimpleNamespace(probe=self.session)),
                ("lead_wake.process_started", self.started),
                ("window.tmux", self.tmux)):
            hook = patch(target, value)
            hook.start()
            self.addCleanup(hook.stop)

    def tmux(self, cfg, *words):
        self.assertIs(cfg, self.cfg)
        if words[0] == "list-panes":
            return self.listed
        self.assertEqual(words[3], self.pane)
        return {"display-message": self.where, "capture-pane": self.screen}[words[0]]

    def context(self, seat=None):
        result = loop.read_lead_context(self.cfg, self.server, seat)
        return result.get("panes", {}).get("lead")

    def lead(self):
        return lead_wake._observe(self.cfg, "lead", self.pane, self.seat, self.server)

    def test_builtin_registry_matches_profiles(self):
        self.assertEqual(adapters.ADAPTERS.keys(), PROFILES.keys())
        for name, profile in PROFILES.items():
            self.assertIs(adapters.adapter(name).profile, profile)
        self.assertIs(adapters.adapter(), adapters.adapter("claude"))

    def test_terminal_parsing_lives_in_each_assistant_module(self):
        for module, names in ((agy, ("agy_state", "_agy_nonempty", "_agy_merge")), (codex, ("codex_state", "codex_empty"))):
            for name in names:
                with self.subTest(name=name):
                    self.assertEqual(getattr(module, name).__module__, module.__name__)
                    self.assertIs(getattr(adapters, name), getattr(module, name))
        self.assertIs(team_observation.codex_empty, codex.codex_empty)

    def test_shared_lead_modules_name_no_assistant(self):
        for module in (team_observation, lead_delivery):
            tree = ast.parse(Path(module.__file__).read_text())
            named = [(node.lineno, node.value) for node in ast.walk(tree)
                     if isinstance(node, ast.Constant) and node.value in PROFILES]
            self.assertEqual(named, [], module.__name__)

    def test_lead_observation_uses_the_callers_pane_probes(self):
        self.where = "30 0 agy 80"
        probes = {"agy": Mock(return_value={"state": "busy"}), "codex": Mock(return_value={"state": "waiting"})}
        for name, probe in probes.items():
            with self.subTest(name=name):
                self.routes["lead"] = name
                seen = team_observation.lead_agent(self.tmux, self.session, probes["agy"], probes["codex"], self.started,
                                                   self.cfg, "lead", self.pane, self.seat, self.server)
                self.assertEqual((seen["agent"], seen["state"]), (name, probe.return_value["state"]))
                probe.assert_called_once_with(self.cfg, self.pane)

    def test_one_registration_serves_member_observation_and_lead_observation_and_delivery(self):
        profile = Profile("sample", "Sample", external=True, numbered=True, percent=True, foreground="sample")

        def probe(tmux, cfg, pane):
            text = tmux(cfg, "capture-pane", "-p", "-t", pane)
            return {"state": text.split(": ")[1], "since": 12, "context_left": 0}

        observe = Mock(side_effect=probe)
        nonempty = Mock(side_effect=lambda screen, width: screen == self.screen and width == 80)
        sender = adapters.LeadSender("agents/sample_input.py", (), lambda code, kind, left: "uncertain")
        implementation = adapters.Adapter(profile, observe, nonempty, lead_sender=sender)
        self.member["agent"] = self.routes["lead"] = profile.name
        with patch.dict(PROFILES, {profile.name: profile}), patch.dict(adapters.ADAPTERS, {profile.name: implementation}):
            self.assertEqual(loop.look(self.member, self.seat), dict(state="idle", since=12, used=0, context_left=0))
            self.assertEqual(self.context(), dict(state="idle", since=12, context_left=0, pane=self.pane,
                                                  agent=profile.name, configured=profile.name))
            seen = self.lead()
            self.assertEqual((seen["state"], seen["agent"], seen["nonempty"]), ("idle", profile.name, True))
            self.assertEqual(seen["pin"], [self.server, self.pane, "30", "birth", "/bin/sample"])
            self.assertEqual(observe.call_count, 3)
            nonempty.assert_called_once_with(self.screen, 80)
            self.session.assert_not_called()

            program, folder = "/tmp/eng/eng.py", "/tmp/team"
            line = FixedLine(ActionKind.WAKE_LEAD, "lead", program=program, folder=folder)
            with patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
                self.assertTrue(lead_input.available(seen["agent"]))
                self.assertEqual(lead_input.send(seen["agent"], line, "lead", "notice", 0, program, folder), "sent")
            self.assertEqual(run.call_args.args[0][1], "/tmp/eng/agents/sample_input.py")
            self.assertEqual(run.call_args.kwargs["input"], str(line))

            for attr, changed in (("where", "30 0 other 80"), ("where", "30 1 sample 80"),
                                  ("server", ["11", "20"]), ("listed", "10 20 %1 1\n")):
                with self.subTest(attr=attr, changed=changed), patch.object(self, attr, changed):
                    self.assertIsNone(self.lead())
            self.started.return_value = None
            self.assertIsNone(self.lead())
            self.assertEqual(observe.call_count, 3)

    def test_builtin_pane_probe_comes_from_the_registry(self):
        reading = dict(state="busy")
        selected = adapters.adapter("agy")
        self.member["agent"] = self.routes["lead"] = "agy"
        self.where = "30 0 agy 80"
        with patch.dict(adapters.ADAPTERS, {"agy": replace(selected, probe=Mock(return_value=reading), lead_sender=None)}):
            self.assertEqual(loop.look(self.member, self.seat)["state"], "busy")
            self.assertEqual(self.context()["state"], "busy")
            self.assertEqual(self.lead()["state"], "busy")
            self.assertFalse(lead_input.available("agy"))

    def test_unknown_assistants_do_not_fall_back_or_run_a_state_command(self):
        sample = Profile("missing", "Missing", external=True, numbered=True)
        with patch.dict(PROFILES, {sample.name: sample}), patch("loop.codex_state") as codex, patch("loop.asked") as asked:
            for name in ("module:probe", "", [], sample.name):
                with self.subTest(name=name):
                    with self.assertRaises(ValidationError):
                        adapters.adapter(name)
                    self.member.update(agent=name, state=["sample"])
                    self.routes["lead"] = name
                    self.assertEqual(loop.look(self.member, self.seat)["state"], "unreadable")
                    self.assertIsNone(self.context(self.seat))
                    self.assertIsNone(self.lead())
            self.session.assert_not_called()
            codex.assert_not_called()
            asked.assert_not_called()

    def test_invalid_registrations_never_observe_or_fall_back_to_session(self):
        profile = Profile("sample", "Sample", external=True, numbered=True)
        probe = Mock(return_value={"state": "idle"})
        nonempty = Mock(return_value=True)
        valid = adapters.Adapter(profile, probe, nonempty)
        self.member.update(agent=profile.name, state=["sample"])
        self.routes["lead"] = profile.name
        with patch("loop.asked") as asked:
            for configured, registered in (
                    (profile, object()),
                    (profile, replace(valid, probe=None)),
                    (profile, replace(valid, probe="probe")),
                    (profile, replace(valid, screen_nonempty=None)),
                    (profile, replace(valid, screen_nonempty=True)),
                    (profile, replace(valid, merge_state="merge")),
                    (profile, replace(valid, profile=replace(profile, external=False))),
                    (profile, replace(valid, profile=replace(profile, numbered=False))),
                    (replace(profile, name="other"), replace(valid, profile=replace(profile, name="other")))):
                with self.subTest(configured=configured, registered=registered), \
                        patch.dict(PROFILES, sample=configured), patch.dict(adapters.ADAPTERS, sample=registered):
                    with self.assertRaises(ValidationError):
                        adapters.adapter("sample")
                    self.assertEqual(loop.look(self.member, self.seat)["state"], "unreadable")
                    self.assertIsNone(self.context(self.seat))
                    self.assertIsNone(self.lead())
            asked.assert_not_called()
        self.session.assert_not_called()
        probe.assert_not_called()
        nonempty.assert_not_called()

    def test_legacy_dashboard_fallback_and_implicit_lead_identity(self):
        with patch("loop.codex_state", return_value={"state": "gone"}) as codex:
            self.assertIsNone(self.context(self.seat))
            self.session.assert_not_called()
            codex.return_value = {"state": "unreadable"}
            self.assertIsNone(self.context())
            self.session.assert_not_called()
            self.assertEqual(self.context(self.seat)["agent"], "claude")
            self.routes["lead"] = "codex"
            self.assertIsNone(self.context(self.seat))
            self.session.assert_called_once_with(self.pane, self.seat)
        self.routes.clear()
        seen = self.lead()
        self.assertTrue(seen["nonempty"])
        self.assertEqual(seen["pin"][-1], "s")
        for member_name in ("Member", "member"):
            self.session.return_value["name"] = member_name
            self.assertIsNone(self.lead())

    def test_agy_lead_checks_foreground_and_uses_its_composer(self):
        self.routes["lead"] = "agy"
        self.where = "30 0 /bin/agy 80"
        self.screen = "─\n>\n─"
        with patch("agents.member_probe.agy_state", return_value={"state": "idle"}) as agy:
            self.assertFalse(self.lead()["nonempty"])
            self.screen = "Prior reply\n" + self.screen
            self.assertTrue(self.lead()["nonempty"])
            agy.reset_mock()
            self.where = "30 0 sh 80"
            self.assertIsNone(self.lead())
            agy.assert_not_called()

    def test_member_state_override_and_agy_merge(self):
        state = dict(state="idle", since=None, used=7, quota=0, model="Sample")
        footer = dict(state="waiting", model="Other", effort="high")
        with patch("loop.asked", side_effect=lambda command: state.copy()), \
             patch("loop.codex_state") as codex, patch("loop.agy_state", return_value=footer):
            self.member["state"] = ["sample"]
            for agent in (None, "codex"):
                self.member["agent"] = agent
                self.assertEqual(loop.look(self.member, self.seat), state)
            self.member["agent"] = "agy"
            self.assertEqual(loop.look(self.member, self.seat), dict(state, state="waiting"))
            footer["model"] = "Sample"
            self.assertEqual(loop.look(self.member, self.seat), dict(state, state="waiting", effort="high"))
            state["state"] = "busy"
            self.assertEqual(loop.look(self.member, self.seat), dict(state, effort="high"))
            self.session.assert_not_called()
            codex.assert_not_called()
