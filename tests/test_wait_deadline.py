"""A declared wait can start after the loop first estimated that a member was idle."""
import json
from unittest.mock import patch

from test_wait_compact_flow import Waits
from test_eng import eng
from domain.idle_cache import request_deadline
from domain.values import ActionKind as Action


class WaitDeadline(Waits):
    def test_estimated_idle_before_question_does_not_expire_managed_delivery(self):
        cfg = eng.team()
        member = cfg["members"]["ben"]
        member.update(agent="codex", manage_context=True, send=["start"], answer_send=["answer"])
        eng.config("lead", json.dumps(cfg))
        pane = member["pane"]
        self.carriers[pane] = {"ben"}
        self.idle("ben", agent="codex", used=1200)
        self.states[pane]["since"] = None
        with patch("loop.codex_state", return_value=self.states[pane]), \
             patch("loop.invoke_send", return_value=(True, "sent")) as send:
            self.round()
            self.now += 600
            task = self.working("ben")
            eng.report("ben", task, "QUESTION", "Which format?")
            self.cross(1350, count=lambda: send.call_count)
            recorded = eng.status()["states"]["ben"]
            self.assertTrue(recorded["idle_since_estimated"])
            self.assertGreater(self.now - recorded["since"], 1800)
            self.round(15)
            send.assert_called_once_with(["answer"], "/compact", retry_busy=True)
        self.assertEqual(self.task(task)["state"], "WAITS")

    def test_known_idle_before_question_keeps_the_earlier_deadline(self):
        cfg = eng.team()
        cfg["limits"]["cache_minutes"] = {cfg["members"]["ada"]["group"]: 20}
        eng.config("lead", json.dumps(cfg))
        self.question()
        self.idle(ago=300, idle_since_estimated=False)
        self.round(900)
        self.assertEqual(self.compacts(), 0)
        self.idle(ago=1200, idle_since_estimated=True)
        self.round(1)
        self.assertEqual(self.compacts(), 1)

    def test_observed_expiry_still_blocks_an_estimated_wait(self):
        self.question()
        self.idle(ago=5000, idle_since_estimated=True, cache_ends=self.now + 600)
        self.round(600)
        self.assertEqual(self.compacts(), 0)

    def test_only_wait_compact_ignores_an_estimated_start(self):
        cfg = {"members": {"m": {"agent": "codex", "group": "sample"}}}
        state = dict(since=100, idle_since_estimated=True, used=100000)
        key = "wait-compact m report 1"
        self.assertIsNone(request_deadline(cfg, "m", state, Action.COMPACT, key))
        for end in (1500, 2200):
            state["cache_ends"] = end
            self.assertEqual(request_deadline(cfg, "m", state, Action.COMPACT, key), end)
        for action, other in ((Action.SAVE, key), (Action.COMPACT, "compact m"),
                              (Action.COMPACT, "wait-compact-other"), (Action.NEXT, "remind m")):
            self.assertEqual(request_deadline(cfg, "m", state, action, other), 1900)
        state.pop("idle_since_estimated")
        self.assertEqual(request_deadline(cfg, "m", state, Action.COMPACT, key), 1900)
