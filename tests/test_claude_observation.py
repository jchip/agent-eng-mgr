"""Optional status-line data requires evidence for every matching transcript."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_claude_idle_effort import cache_data, write_cache
import loop
from agents import claude_probe
from agents.adapters import ProbeIO
from engine.team_observation import display_reading, lead_agent, live_lead_panes, read_lead_context


class ClaudeObservation(unittest.TestCase):
    def test_claude_probe_imports_in_a_fresh_interpreter(self):
        eng = Path(__file__).resolve().parents[1] / "eng"
        result = subprocess.run([sys.executable, "-B", "-c", "from agents import claude_probe"],
                                env={**os.environ, "PYTHONPATH": str(eng)}, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_stat_keeps_transcript_read_and_blocks_older_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder, "sample.jsonl")
            old.touch()
            write_cache(old, cache_data(old))
            current = str(Path(folder, "other", old.name))
            with patch("loop.sessions", return_value=[("%1", 0, {"sessionId": old.stem})]), \
                 patch("loop.glob.glob", return_value=[str(old), current]), \
                 patch("loop.os.path.getmtime", side_effect=[10, 20]), \
                 patch("loop.last_step", side_effect=[{}, {"used": 42}]):
                reading = loop.claude("%1", None)
            self.assertEqual((reading["used"], reading["wrote"]), (42, 20))
            self.assertNotIn("model", reading)
            self.assertNotIn("effort", reading)


class ClaudeHookFallback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.team = Path(self.tmp.name).resolve() / ".temp" / "eng-mgr"
        self.status = self.team / "status"
        self.status.mkdir(parents=True)
        (self.team / "team.json").write_text("{}", encoding="utf-8")
        self.now = int(time.time())
        born = patch.object(claude_probe, "process_started_at", side_effect=lambda token: token[0] + token[1] / 1e6)
        born.start()
        self.addCleanup(born.stop)
        self.identity = Mock(side_effect=lambda pane, s: [100, [self.now - 10, 500000], s.get("procStart"), pane, None])

    def write_event(self, session, payload, *, filename=None, mtime=None):
        path = self.status / (filename or f"claude-{session}.event.json")
        path.write_text(json.dumps(payload), encoding="utf-8")
        ts = mtime if mtime is not None else payload["at"]
        os.utime(path, (ts, ts))
        return path

    def probe(self, session_rec, *, registrations=None):
        with patch("agents.claude_probe.glob.glob", return_value=[]):
            return claude_probe.claude(
                registrations or (lambda _: [("%1", 0, session_rec)]),
                self.identity,
                lambda *_: {},
                "%1",
                lambda pid: ("%1", 0),
                folder=lambda: str(self.team),
            )

    def test_native_session_status_stays_primary(self):
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        for state in ("busy", "waiting", "idle", "shell"):
            with self.subTest(state=state):
                got = self.probe({"pid": 100, "sessionId": "sess-1", "status": state,
                                  "statusUpdatedAt": (self.now - 3) * 1000})
                self.assertEqual((got["state"], got["since"]), (state, float(self.now - 3)))
                self.assertNotIn("hook_state", got)

    def test_fallback_deterministic_idle_busy_and_background_work(self):
        base = {"pid": 100, "sessionId": "sess-1", "startedAt": (self.now - 20) * 1000}
        for event, extra, expected in (
            ("Stop", {}, "idle"),
            ("SessionStart", {}, None),
            ("SessionStart", {"fully_idle": True}, "idle"),
            ("Stop", {"fully_idle": False}, None),
            ("UserPromptSubmit", {}, "busy"),
            ("Stop", {"background_task_count": 1}, "busy"),
            ("SessionStart", {"session_cron_count": 1}, "busy"),
        ):
            with self.subTest(event=event, extra=extra):
                self.write_event("sess-1", {"session_id": "sess-1", "event": event, "at": self.now - 5, **extra})
                got = self.probe(dict(base))
                self.assertEqual((got["state"], got["since"]), ("unknown", None))
                shown = display_reading(got)
                self.assertEqual((shown["state"], shown["since"]), (expected or "unknown", self.now - 5 if expected else None))
                self.assertEqual(got.get("hook_state"), expected)
                self.assertNotIn("user_prompt", got)

    def test_untrusted_stale_or_unverified_session_stays_unknown(self):
        # Stale hook from before sessionSince / startedAt
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 50})
        got = self.probe({"pid": 100, "sessionId": "sess-1", "sessionSince": (self.now - 10) * 1000})
        self.assertNotIn("hook_state", got)

        # Mismatched session_id inside the file
        self.write_event("sess-1", {"session_id": "other-sess", "event": "Stop", "at": self.now - 5})
        got = self.probe({"pid": 100, "sessionId": "sess-1", "startedAt": (self.now - 20) * 1000})
        self.assertNotIn("hook_state", got)

        # Symlinked event file
        real = self.write_event("other", {"session_id": "sess-1", "event": "Stop", "at": self.now - 5})
        link = self.status / "claude-sess-1.event.json"
        link.unlink()
        link.symlink_to(real)
        got = self.probe({"pid": 100, "sessionId": "sess-1", "startedAt": (self.now - 20) * 1000})
        self.assertNotIn("hook_state", got)

        # Broken continuation (unverified session) stays unknown even with valid hook
        link.unlink()
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 5})
        with patch("agents.claude_probe.registration", return_value={}):
            got = claude_probe.claude(lambda _: [], lambda *_: None, lambda *_: {}, "%1", None, folder=lambda: str(self.team))
        self.assertEqual(got["state"], "unknown")

    def test_freshness_needs_both_process_birth_and_native_update_boundaries(self):
        session = {"pid": 100, "sessionId": "sess-1"}
        for at, record in ((self.now - 11, session), (self.now - 10, session),
                           (self.now - 4, {**session, "statusUpdatedAt": (self.now - 3) * 1000}),
                           (self.now - 4, {**session, "sessionSince": (self.now - 3) * 1000}),
                           (self.now - 4, {**session, "statusUpdatedAt": (self.now - 4) * 1000 + 1})):
            with self.subTest(record=record, at=at):
                self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": at}, mtime=self.now - 1)
                self.assertNotIn("hook_state", self.probe(record))
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        got = self.probe({**session, "statusUpdatedAt": (self.now - 3) * 1000})
        self.assertEqual((got["hook_state"], got["hook_since"]), ("idle", self.now - 2))

    def test_hook_paths_require_a_safe_session_and_a_matching_live_identity(self):
        from agents import integration_check

        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        with patch.object(integration_check, "open_status", wraps=integration_check.open_status) as opened:
            for bad in (None, "../away", "bad.name", "a" * 129):
                with self.subTest(session=bad):
                    self.assertNotIn("hook_state", self.probe({"pid": 100, "sessionId": bad}))
            for bad in (None, [100, None, None, "%1", None], [101, [1, 0], None, "%1", None],
                        [100, [1, 0], "old", "%1", None], [100, [1, 0], None, "%2", None]):
                with self.subTest(identity=bad), patch.object(self, "identity", return_value=bad):
                    self.assertNotIn("hook_state", self.probe({"pid": 100, "sessionId": "sess-1"}))
            opened.assert_not_called()

    def test_hook_is_discarded_if_either_the_process_or_the_registration_changes_during_the_read(self):
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        session = {"pid": 100, "sessionId": "sess-1"}
        old = self.identity("%1", session)
        new = [100, [self.now - 1, 0], None, "%1", None]
        with patch.object(self, "identity", side_effect=(old, new)):
            self.assertNotIn("hook_state", self.probe(session))
        registrations = Mock(side_effect=([("%1", 0, session)], [("%1", 0, {**session, "sessionId": "sess-2"})]))
        self.assertNotIn("hook_state", self.probe(session, registrations=registrations))

    def test_recent_hook_cannot_revive_a_registration_left_by_a_previous_process(self):
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        file = Path(self.tmp.name, ".claude", "sessions", "100.json")
        file.parent.mkdir(parents=True)
        file.write_text(json.dumps({"pid": 100, "sessionId": "sess-1", "_registered_at": self.now}), encoding="utf-8")
        with patch.dict(os.environ, HOME=self.tmp.name):
            os.utime(file, (self.now - 20,) * 2)
            [stale] = claude_probe._registrations()
            self.assertNotIn("hook_state", self.probe(stale))
            os.utime(file, (self.now - 4,) * 2)
            [fresh] = claude_probe._registrations()
            self.assertEqual(self.probe(fresh)["hook_state"], "idle")

    def test_loop_observation_works_without_a_bound_source(self):
        session = {"pid": 100, "sessionId": "sess-1"}
        with patch.object(loop, "_source", None), patch.object(loop, "sessions", return_value=[("%1", 0, session)]), \
                patch.object(loop, "model_process", self.identity), patch.object(claude_probe.glob, "glob", return_value=[]):
            got = loop.claude("%1", lambda _: ("%1", 0))
        self.assertEqual(got["state"], "unknown")
        self.assertNotIn("hook_state", got)

    def test_lead_status_observes_hook_idle_without_giving_it_to_the_delivery_probe(self):
        self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 2})
        reading = self.probe({"pid": 100, "sessionId": "sess-1"})
        server, pane = ["1", "2"], "%1"
        cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": pane}, "lead_agents": {"lead": "claude"}}, "members": {}}

        def tmux(cfg, command, *args):
            return "1 2 %1 0" if command == "list-panes" else "100 0 claude 120"

        probe = lambda *_: reading
        context = read_lead_context(lambda *args: live_lead_panes(tmux, *args), ProbeIO(tmux, probe), cfg, server)
        delivery = lead_agent(tmux, probe, None, None, lambda _: [1, 0], cfg, "lead", pane, None, server)
        self.assertEqual(context["panes"]["lead"]["state"], "idle")
        self.assertEqual(delivery["state"], "unknown")

    def test_team_round_uses_hook_state_for_scheduling_while_delivery_stays_native(self):
        from test_eng import ROOT, eng
        from engine import team_round
        from store import state as store_state

        with tempfile.TemporaryDirectory() as team_tmp, \
             patch.dict(os.environ, ENG_DIR=str(Path(team_tmp).resolve() / "team")):
            with open(os.path.join(ROOT, "team.example.json")) as f:
                cfg = json.load(f)
            cfg["members"] = {"ada": {"name": "ada", "group": "blue", "levels": ["low"], "pane": "%1"}}
            cfg["meta"]["project"] = "sample"
            eng.init()
            eng.config(None, json.dumps(cfg))
            with eng.data() as db:
                store_state.value(db, "mode", "live")
            import re
            no = int(re.search(r"Task (\d+)", eng.change("lead", None, {"kind": "read", "title": "work", "only": ["ada"]}))[1])

            self.write_event("sess-1", {"session_id": "sess-1", "event": "UserPromptSubmit", "at": self.now - 5})
            busy_reading = self.probe({"pid": 100, "sessionId": "sess-1"})
            self.write_event("sess-1", {"session_id": "sess-1", "event": "Stop", "at": self.now - 3})
            idle_reading = self.probe({"pid": 100, "sessionId": "sess-1"})

            def run_round(reading):
                observer = team_round.Observer(
                    server=lambda *_: None,
                    seats=lambda *_: lambda *_: ("%1", 0),
                    numbered=lambda *_: False,
                    placed=lambda c, _: {**c, "lost": {}},
                    look=lambda m, seat: dict(reading),
                    lead_context=lambda *_: {},
                    timer=lambda *_: None,
                )
                recorder = team_round.Recorder(team=eng.team, dead_after=60, settle=10)
                with eng.data() as db:
                    baseline = team_round.Baseline.read(db)
                seen = observer.observe(eng.team(), baseline)
                with eng.data() as db:
                    seen, _ = recorder.record(db, seen)
                    assigned = loop.assign_ready(db, eng.team(), seen.states, self.now + loop.REMIND + 5)
                    saved = dict(store_state.value(db, "states") or {})
                return saved, assigned

            saved_busy, assigned_busy = run_round(busy_reading)
            self.assertEqual(saved_busy["ada"]["state"], "busy")
            self.assertEqual(assigned_busy, {})

            saved_idle, assigned_idle = run_round(idle_reading)
            self.assertEqual(saved_idle["ada"]["state"], "idle")
            self.assertEqual(saved_idle["ada"]["since"], self.now - 3)
            self.assertEqual(assigned_idle["ada"]["id"], no)

            # Actual delivery probe still sees native state "unknown" and refuses to type.
            key = f"next {no}"
            with eng.data() as db:
                db.execute(
                    "INSERT INTO notice (at, mark, key, member, task, text, helper, types) VALUES (?,?,?,?,?,?,?,?)",
                    (self.now, "NOW", key, "ada", no, f"Run: aem next {no}", "ada", "next"),
                )
                job, out = loop.prepare_send(db, eng.team(), dict(idle_reading), key)
            self.assertIsNone(job)
            self.assertTrue(out and out[0]["key"].startswith("not typed "))
