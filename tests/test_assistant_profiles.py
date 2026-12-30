"""Exercise assistant policy without a team, pane or runtime adapter."""
from dataclasses import FrozenInstanceError, replace
import unittest
from unittest.mock import patch

import test_eng
from domain.assistants import PROFILES, Profile, member, profile
from domain.config import ConfigValidator
from domain.errors import ValidationError
from domain.idle_cache import deadline
from engine.idle_rotation import measurement
from views import dashboard_parts, status


class AssistantProfiles(unittest.TestCase):
    def setUp(self):
        self.m = dict(name="worker", group="g", levels=["one"])
        self.cfg = dict(meta=dict(project="sample", lead=["lead"]), levels=["one"],
                        kinds=dict(look=dict(level="one", helper="help")), members={"m": self.m})

    def test_builtins_and_implicit_member(self):
        self.assertEqual(member({}), Profile("claude", "", external=False, numbered=True))
        self.assertIs(profile(), PROFILES["claude"])
        self.assertEqual(profile("codex"), Profile("codex", "Codex", True, False, percent=True, cache_seconds=1800))
        self.assertEqual(profile("agy"), Profile("agy", "agy", True, True, foreground="agy"))
        with self.assertRaises(FrozenInstanceError):
            profile().label = "changed"
        self.cfg["meta"]["lead_agents"] = {"lead": "claude"}
        self.assertEqual(ConfigValidator.validate(self.cfg), [])
        self.m["agent"] = "claude"
        self.assertIn("members.m.agent", str(ConfigValidator.validate(self.cfg)))

    def test_unknown_and_malformed_ids(self):
        for name in ("missing.module", "", " ", [], {}, True, 1, None):
            with self.subTest(name=name):
                if name is not None:
                    with self.assertRaises(ValidationError):
                        profile(name)
                self.cfg["meta"]["lead_agents"] = {"lead": name}
                self.m["agent"] = name
                errors = ConfigValidator.validate(self.cfg)
                self.assertIn("members.m.agent", str(errors))
                self.assertIn("meta.lead_agents.lead", str(errors))

    extra = Profile("extra", "Sample", external=True, numbered=True, percent=True, cache_seconds=90)

    @patch.dict(PROFILES, extra=extra)
    def test_both_roles_and_context_guards(self):
        self.cfg["meta"]["lead_agents"] = {"lead": "extra"}
        self.m.update(agent="extra")
        self.assertEqual(ConfigValidator.validate(self.cfg), [])
        self.m.update(manage_context=True)
        self.assertIn("send and answer_send", str(ConfigValidator.validate(self.cfg)))
        self.m.update(send=["start"], answer_send=["reply"])
        self.assertEqual(ConfigValidator.validate(self.cfg), [])
        self.assertIsNone(measurement(self.m, dict(used=0)))
        self.assertIs(measurement(self.m, dict(context_left=100)), False)
        self.m.update(state=["probe"])
        self.assertIs(measurement(self.m, dict(used=0)), False)

    @patch.dict(PROFILES, extra=extra)
    def test_cache_precedence(self):
        self.m["agent"] = "extra"
        self.assertEqual(deadline(self.cfg, "m", dict(since=10)), (100, "estimated"))
        self.assertEqual(deadline(self.cfg, "m", dict(since=10, agent="agy")), (None, "unknown"))
        self.cfg["limits"] = dict(cache_minutes={"g": 1})
        self.assertEqual(deadline(self.cfg, "m", dict(since=10)), (70, "estimated"))
        self.assertEqual(deadline(self.cfg, "m", dict(since=10, cache_ends=50)), (50, "observed"))

    def test_presentation_and_legacy_lead(self):
        seen = dict(agent="extra", state="idle", model="sample", effort="low", context_left=0, used=0, quota=8)
        data = dict(names={"m": "worker"}, members={"m": []}, states={"m": seen}, plain={"m": "free"},
                    out={}, context={}, tasks=[], leads={"lead": None}, lead_context={"lead": {"context_left": 7}},
                    lead_wake=dict(blocked=False, unanswered=False, count=0, tries=0, last_at=None))
        for percent in (True, False):
            with self.subTest(percent=percent), patch.dict(PROFILES, extra=replace(self.extra, percent=percent)):
                lead, row = dashboard_parts.members_part(data, 100, 120, quota=10)[4]
                self.assertIn("Agent   Codex", lead.details)
                self.assertIn("Context remaining   7%", lead.details)
                self.assertIn("Agent   Sample", row.details)
                self.assertIn("Effort   low", row.details)
                self.assertNotIn("Context   0 tokens", row.details)
                text = "".join(t for t, _ in row)
                self.assertIn("🧠0% left" if percent else "🧠   -", text)
                self.assertIn("sample low" if percent else "sample", text)
                line = status.members(data, {}, None)[1]
                self.assertIn("0% left" if percent else "-  Sample  sample  low  quota 8%", line)
