"""Claude model continuity for one configured identity on a private tmux server."""
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from test_eng import ROOT, eng
import test_window
import dash
import loop


class ModelIdentity(unittest.TestCase):
    def test_cache_is_bound_to_member_config_process_and_agent(self):
        cfg = {"members": {"m": {"name": "member", "pane": "%1"}, "n": {"name": "other", "pane": "%2"}}}
        state = {"m": {"model": "claude-sample", "_model_identity": [7, "start", None, "%1", "member"]}}
        cache = loop.retain_models(cfg, state, {})
        for m, identity, can_reuse in ((cfg["members"]["m"], [7, "start", None, "%1", "member"], True),
                                      (cfg["members"]["m"], [7, "new-start", None, "%1", "member"], False),
                                      (cfg["members"]["m"], [8, "start", None, "%1", "member"], False),
                                      ({"name": "different", "pane": "%1"}, [7, "start", None, "%1", "member"], False),
                                      ({"name": "member", "pane": "%1", "agent": "codex"}, [7, "start", None, "%1", "member"], False),
                                      ({"name": "member", "pane": "%1", "state": ["status"]}, [7, "start", None, "%1", "member"], False)):
            with self.subTest(member=m, identity=identity):
                states = {"m": {"_model_identity": identity}}
                loop.retain_models({"members": {"m": m}}, states, cache)
                self.assertEqual(states["m"].get("model"), "claude-sample" if can_reuse else None)
        states = {"n": {"_model_identity": [7, "start", None, "%1", "member"]}}
        loop.retain_models(cfg, states, cache)
        self.assertNotIn("model", states["n"])

    def test_no_cache_without_proven_process_identity(self):
        cfg = {"members": {"m": {"name": "member"}}}
        cache = loop.retain_models(cfg, {"m": {"model": "claude-sample"}}, {})
        state = {"m": {}}
        loop.retain_models(cfg, state, cache)
        self.assertNotIn("model", state["m"])
        with patch("loop.process_started", return_value=None):
            self.assertIsNone(loop.model_process("%1", {"pid": 7, "name": "member"}))
        synthetic = {"m": {"model": "<synthetic>", "_model_identity": [7, "start", None, "%1", "member"]}}
        self.assertFalse(loop.retain_models(cfg, synthetic, {}))

    def test_process_birth_token_is_stable_for_this_process(self):
        token = loop.process_started(os.getpid())
        self.assertIsNotNone(token)
        self.assertEqual(token, loop.process_started(os.getpid()))

    def test_linux_birth_token_and_unavailable_native_api(self):
        stat = "7 (sample ) worker) S " + " ".join(str(i) for i in range(1, 20))
        with patch.object(loop.sys, "platform", "linux"), \
             patch("builtins.open", side_effect=[io.StringIO(stat), io.StringIO("boot-token\n")]):
            self.assertEqual(loop.process_started(7), ["boot-token", "19"])
        with patch.object(loop.sys, "platform", "darwin"), patch.object(loop.ctypes, "CDLL", side_effect=OSError):
            self.assertIsNone(loop.process_started(7))

    def test_observed_replacement_or_unbound_new_model_discards_the_old_cache(self):
        cfg = {"members": {"m": {"name": "member"}}}
        identity = [7, "start", None, "%1", "member"]
        original = loop.retain_models(cfg, {"m": {"model": "claude-old", "_model_identity": identity}}, {})
        for state in ({"_model_identity": [8, "new", None, "%1", "member"]}, {"model": "claude-new"}):
            cache = loop.retain_models(cfg, {"m": state}, original)
            self.assertNotIn("m", cache)
            later = {"m": {"_model_identity": identity}}
            loop.retain_models(cfg, later, cache)
            self.assertNotIn("model", later["m"])


class ModelClear(test_window.Windows):
    sess = test_window.Live.sess

    def answer(self, model):
        _, session = self.sess()
        path = Path(self.dir, ".claude", "projects", "x", session["sessionId"] + ".jsonl")
        entry = {"type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                 "message": {"model": model, "usage": {"input_tokens": 10}, "content": []}}
        with path.open("a") as out:
            out.write(json.dumps(entry) + "\n")

    def cli(self):
        return subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "status", "--dir", self.team],
                              capture_output=True, text=True, timeout=15, check=True).stdout

    def test_clear_preserves_model_until_next_answer(self):
        self.answer("claude-sample-old")
        self.round()
        old_id = self.sess()[1]["sessionId"]
        self.assertEqual(eng.status()["states"]["ada"]["model"], "claude-sample-old")
        self.tmux("send-keys", "-t", self.pane(), "/clear", "Enter")
        self.until(lambda: self.sess()[1]["sessionId"] != old_id)
        restart = subprocess.run([sys.executable, os.path.join(ROOT, "eng", "eng.py"), "run", "--dir", self.team,
                                  "--rounds", "1"], capture_output=True, text=True, timeout=15, check=True)
        self.assertNotIn("the round failed:", restart.stdout)
        self.assertEqual(eng.status()["states"]["ada"]["model"], "claude-sample-old")
        self.assertIn("claude-sample-old", self.cli())
        self.assertIn("sample-old", dash.plain(dash.picture(dash.snapshot(), 200, 40, time.time())))
        self.round(30)
        self.assertEqual(eng.status()["states"]["ada"]["model"], "claude-sample-old")
        self.answer("claude-sample-new")
        self.round()
        self.assertEqual(eng.status()["states"]["ada"]["model"], "claude-sample-new")
        self.assertIn("claude-sample-new", self.cli())

    def test_different_process_does_not_inherit_model(self):
        self.answer("claude-sample-old")
        self.round()
        pane = self.pane()
        self.tmux("kill-pane", "-t", pane)
        replacement = self.window("replacement")
        self.settings(lambda c: c["members"]["ada"].update(pane=replacement))
        self.round()
        self.assertNotIn("model", eng.status()["states"]["ada"])
        self.assertNotIn("claude-sample-old", self.cli())

    def test_changing_agent_invalidates_cached_model_before_a_round(self):
        self.answer("claude-sample-old")
        self.round()
        old_id = self.sess()[1]["sessionId"]
        self.settings(lambda c: c["members"]["ada"].update(agent="codex"))
        self.assertNotIn("model", eng.status()["states"]["ada"])
        self.assertNotIn("claude-sample-old", self.cli())
        self.settings(lambda c: c["members"]["ada"].pop("agent"))
        self.tmux("send-keys", "-t", self.pane(), "/clear", "Enter")
        self.until(lambda: self.sess()[1]["sessionId"] != old_id)
        self.round()
        self.assertNotIn("model", eng.status()["states"]["ada"])

    def test_config_change_during_a_round_cannot_restore_the_old_model(self):
        self.answer("claude-sample-old")
        self.round()
        real, changed = loop.read_timer, []
        def reconfigure(cfg, member, state, now):
            if not changed:
                changed.append(True)
                self.settings(lambda c: c["members"]["ada"].update(agent="codex"))
                self.settings(lambda c: c["members"]["ada"].pop("agent"))
            return real(cfg, member, state, now)
        with patch("loop.read_timer", side_effect=reconfigure):
            self.round()
        self.assertNotIn("model", eng.status()["states"]["ada"])
        with eng.data() as db:
            self.assertNotIn("ada", loop.value(db, "claude_models") or {})

    def test_team_rename_drops_model_before_next_round(self):
        import shuffle
        self.answer("claude-sample-old")
        self.round()
        cfg = eng.team()
        cfg["members"]["ada"]["name"] = "renamed"
        shuffle.apply("lead", json.dumps(cfg))
        self.assertNotIn("model", eng.status()["states"]["ada"])
        self.assertNotIn("claude-sample-old", self.cli())

    def test_temporarily_missing_process_does_not_transfer_model(self):
        self.answer("claude-sample-old")
        self.round()
        old_id = self.sess()[1]["sessionId"]
        self.tmux("send-keys", "-t", self.pane(), "/clear", "Enter")
        self.until(lambda: self.sess()[1]["sessionId"] != old_id)
        real = loop.look
        def missing(member, seat):
            return {"state": "gone", "since": None, "used": 0} if member["name"] == "ada" else real(member, seat)
        with patch("loop.look", side_effect=missing):
            self.round()
        self.assertNotIn("model", eng.status()["states"]["ada"])
        self.round()
        self.assertEqual(eng.status()["states"]["ada"]["model"], "claude-sample-old")

    def test_status_sanitizes_model_controls(self):
        self.answer("claude-sample\x1b[2J\nnext")
        self.round()
        status = self.cli()
        self.assertNotIn("\x1b", status)
        self.assertNotIn("\nnext", status)
