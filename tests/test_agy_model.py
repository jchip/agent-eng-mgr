"""Compare the configured agy model with a native reading for the current foreground job."""
import json
from pathlib import Path
from unittest.mock import patch

from test_agy import screen
from test_eng import Case, eng
from agents import agy_model
from domain.model_roles import agy_model_disagrees
from engine import team_round
from store import notices
from store.state import value
import loop


TARGET = "gemini-4-neon-high"
PIN = ["10", "20"]
PANE = "%40"
JOB = ["40", 50, 60]


class AgyModel(Case):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"]["ada"].update(agent="agy", pane=PANE, state=["status"])
        cfg["meta"]["model_defaults"] = {"agy": TARGET}
        cfg["meta"]["tmux"] = str(Path(self.dir, "socket"))
        eng.config("lead", json.dumps(cfg))
        self.cfg = eng.team()
        self.placed = {**self.cfg, "lost": {}, "env": [], "numbered": ["ada"]}
        with eng.data() as db:
            value(db, "tmux", PIN)
        self.now = 100

    def test_comparison_accepts_aliases_and_requires_unambiguous_evidence(self):
        for target, actual, effort, expected in (
                (TARGET, "Gemini Neon", "High", False), (TARGET, "Gemini Neon (High)", None, False),
                (TARGET, "Gemini Neon", "low", True), (TARGET, "Gemini Helium", None, True),
                (TARGET, "gemini-3-neon", "high", True), (TARGET, "Gemini Neon", None, None),
                (TARGET, "Gemini Neon", "unknown", None), (TARGET, "Gemini Neon (High)", "low", None),
                (TARGET, "Unknown", "low", None), (TARGET, None, "low", None),
                ("unknown", "Gemini Helium", "low", None), ("gemini-4-neon", "Gemini Neon", None, False),
                ("gemini-4-neon-max", "Gemini Neon", "max", False),
                ("gemini-4-neon-preview", "gemini-4-neon-thinking", None, True),
                ("gemini-4-neon-3", "Gemini Helium", None, None),
                ("gemini-4.1-neon-high", "gemini-4-1-neon-high", None, False)):
            with self.subTest(target=target, actual=actual, effort=effort):
                self.assertIs(agy_model_disagrees(target, actual, effort), expected)
        overrides = {"gemini": {"sample": "staff", "example": "staff"}}
        self.assertIs(agy_model_disagrees("gemini-sample-low", "Example", "low", overrides), True)
        self.assertIsNone(agy_model_disagrees("gemini-sample-low", "Example", "low",
                                            {**overrides, "gpt": {"example": "staff"}}))

    def capture(self, model, effort, *, pin=PIN, pane=PANE, pid="30", foreground="agy", history=()):
        footer = "? for shortcuts    " + model + (f" · {effort}" if effort else "")
        text, y = screen(footer=footer, before=history)
        return f"{' '.join(pin)} {pane} {pid} $0 @1 {y} 2 100 0 0 {foreground}\n{text}"

    def test_sample_uses_only_the_pinned_native_screen_and_same_foreground_job(self):
        capture = self.capture("Gemini Helium", "low", history=("Earlier model: Gemini Neon · high",))
        def read(text, jobs):
            with patch.object(agy_model, "_foreground", side_effect=jobs):
                return agy_model.reading(lambda cfg, *args: text if ";" in args else "30", self.cfg, PANE, PIN)
        self.assertEqual(read(capture, [JOB, JOB]),
                         dict(model="Gemini Helium", effort="low", session=[*PIN, PANE, *JOB]))
        for bad in (self.capture("Gemini Helium", "low", pin=["11", "20"]),
                    self.capture("Gemini Helium", "low", pane="%5"),
                    self.capture("Gemini Helium", "low", pid="31"),
                    self.capture("Gemini Helium", "low", foreground="sh")):
            self.assertIsNone(read(bad, [JOB, JOB]))
        self.assertIsNone(read(capture, [JOB, [JOB[0], 51, 60]]))
        self.assertIsNone(read(capture, [None]))

    def round(self, model, effort, job=JOB, server=PIN, *, replace_during_read=False,
              target_during_read=None, state_name="busy"):
        self.now += 1
        def tmux(cfg, *args):
            if ";" not in args:
                self.assertEqual(args, ("display-message", "-p", "-t", PANE, "#{pane_pid}"))
                return "30"
            if replace_during_read:
                with eng.data() as db:
                    value(db, "replaced", {"ada": self.now})
            if target_during_read:
                cfg = eng.team()
                cfg["meta"]["model_defaults"]["agy"] = target_during_read
                eng.config("lead", json.dumps(cfg))
            return self.capture(model, effort, pin=server)
        state = dict(state=state_name, since=None, used=0, model="Gemini Helium", model_source="state")
        with patch("window.server", return_value=server), patch("window.seats"), \
             patch("loop.placed", return_value=self.placed), patch("loop.look", return_value=state), \
             patch("window.tmux", side_effect=tmux), patch("loop.lead_wake.LeadWake"), \
             patch.object(agy_model, "_foreground", return_value=job), patch.object(team_round.time, "time", return_value=self.now):
            loop.one_round()
        with eng.data() as db:
            return [n for n in notices.unread(db, True) if n["key"].startswith("agy model ")]

    def test_round_uses_only_native_model_and_clears_then_rearms_the_notice(self):
        original = Path(self.team, "team.json").read_bytes()
        self.assertEqual(self.round("Gemini Neon", "high"), [])
        self.assertEqual(self.round("Unknown", "low"), [])
        self.assertEqual(self.round("Gemini Neon", None), [])
        warnings = self.round("Gemini Neon", "low")
        self.assertEqual(len(warnings), 1)
        warning = warnings[0]
        self.assertEqual((warning["mark"], warning["member"], warning["helper"], warning["types"]),
                         ("NOW", "ada", "lead", None))
        self.assertIn("Gemini Neon · low", warning["text"])
        self.assertIn(TARGET, warning["text"])
        self.assertEqual(self.round("gemini-4-neon-low", None), [warning])
        self.assertEqual(self.round("Gemini Neon", None), [warning])
        self.assertEqual(self.round("Gemini Neon", "high"), [])
        warnings = self.round("Gemini Neon", "low")
        self.assertEqual(len(warnings), 1)
        self.assertNotEqual(warnings[0]["key"], warning["key"])
        self.assertEqual(Path(self.team, "team.json").read_bytes(), original)

    def test_round_retires_old_identity_and_refuses_stale_observations(self):
        self.assertEqual(self.round("Gemini Helium", "low", replace_during_read=True), [])
        self.assertEqual(self.round("Gemini Helium", "low", server=["12", "21"]), [])
        self.assertEqual(len(self.round("Gemini Helium", "low")), 1)
        self.assertEqual(self.round("Gemini Helium", "low", replace_during_read=True), [])
        old, = self.round("Gemini Helium", "low")
        new_job = ["41", 50, 60]
        new, = self.round("Gemini Helium", "low", job=new_job)
        self.assertNotEqual(new["key"], old["key"])
        self.assertEqual(self.round("Unknown", None, job=["42", 50, 60]), [])
        self.assertEqual(len(self.round("Gemini Helium", "low")), 1)
        self.assertEqual(self.round("Unknown", None, job=None, state_name="gone"), [])

    def test_round_ignores_observation_for_a_changed_target(self):
        self.assertEqual(len(self.round("Gemini Helium", "low")), 1)
        self.assertEqual(self.round("Gemini Hydrogen", "low", target_during_read="gemini-4-helium-low"), [])
        self.assertEqual(self.round("Gemini Helium", "low"), [])
        with eng.data() as db:
            self.assertEqual(value(db, "agy_model_warnings"), {})
