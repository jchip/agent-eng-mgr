"""Lead observation on synthetic, pinned tmux captures."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from engine.lead_cache import update_episode
from engine.team_observation import lead_agent


class LeadObservation(unittest.TestCase):
    def setUp(self):
        self.cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%1"},
                             "lead_agents": {"lead": "codex"}}, "members": {}}
        self.screen = "Prior conversation\n›\n\ngpt-0.1 · ? for shortcuts"
        self.state = {"state": "idle"}

    def tmux(self, cfg, *words):
        if words[0] == "list-panes":
            return "10 20 %1 0\n"
        if words[0] == "display-message":
            return "30 0 " + self.cfg["meta"]["lead_agents"]["lead"]
        return self.screen

    def observe(self):
        return lead_agent(self.tmux, lambda p, s: self.state, lambda c, p: self.state,
                          lambda c, p: self.state, lambda pid: 100, self.cfg, "lead", "%1", None, ["10", "20"])

    def test_only_percent_leads_use_display_changes_for_low_context_and_cache_age(self):
        for agent in ("claude", "agy", "codex"):
            self.cfg["meta"]["lead_agents"]["lead"] = agent
            self.state.update(session="sample", used=10000, context_left=60)
            episode = update_episode(None, self.observe(), 1)
            self.state["context_left"] = 5
            seen = self.observe()
            self.assertEqual(seen["session"], "sample")
            self.assertEqual(seen["used"], 10000)
            self.assertEqual(seen["context_left"], 5 if agent == "codex" else None)
            episode = update_episode(episode, seen, 2)
            self.assertEqual(episode["at"], 2 if agent == "codex" else 1)
            self.state["used"] += 1
            self.assertEqual(update_episode(episode, self.observe(), 3)["at"], 3)

    def test_unknown_usage_nonempty_and_obvious_empty(self):
        self.assertTrue(self.observe()["nonempty"])
        self.state["context_left"] = 100
        self.screen = "› Ask Codex to do anything\n\ngpt-0.1 · Context 100% left"
        self.assertFalse(self.observe()["nonempty"])
        self.screen = ">_ Generic client\n~/project\nLocal  ⌃x b cycle\n› Ask Codex to do anything\n\ngpt-0.1 · ? for shortcuts"
        self.assertFalse(self.observe()["nonempty"])
        self.state.pop("context_left")
        self.assertFalse(self.observe()["nonempty"])
        self.state["context_left"] = 100
        self.screen = "Prior conversation\n› Ask Codex to do anything\n\ngpt-0.1 · Context 100% left"
        self.assertTrue(self.observe()["nonempty"])

    def test_server_and_lead_pin_are_required(self):
        self.cfg["meta"]["lead"] = ["other"]
        self.assertIsNone(self.observe())

    def test_claude_member_session_is_not_a_lead(self):
        self.cfg["meta"]["lead_agents"]["lead"] = "claude"
        self.cfg["members"] = {"member": {"name": "member"}}
        result = lead_agent(self.tmux, lambda p, s: {"state": "idle", "session": "s", "name": "member", "used": 5},
                            lambda c, p: {}, lambda c, p: {}, lambda pid: 100,
                            self.cfg, "lead", "%1", None, ["10", "20"])
        self.assertIsNone(result)
