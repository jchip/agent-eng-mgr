"""External model names are display metadata, independent of delivery guards."""
import sys
from unittest.mock import patch

from test_codex_display import row
from test_eng import Case, eng
import dash
import loop


MODEL = "claude-Example  Model (High)"


def command(output):
    return [sys.executable, "-c", f"print({output!r})"]


class ExternalModel(Case):
    def test_three_fields_unknowns_and_malformed_values(self):
        expected = dict(state="idle", used=4200, quota=7.5, since=None)
        self.assertEqual(loop.asked(command("idle 4200 7.5   ")), expected)
        self.assertEqual(loop.asked(command("busy ? ?")), dict(state="busy", used=0, quota=None, since=None, context_unknown=True))
        for output in ("idle 42", "idle bad 10 Example", "idle 42 bad Example"):
            self.assertEqual(loop.asked(command(output))["state"], "unreadable")
        state = loop.asked(command(" idle\t4200  7.5  " + MODEL + "  "))
        self.assertEqual({k: state[k] for k in expected}, expected)
        self.assertEqual(state.get("model"), MODEL)

    def test_agy_model_and_effort(self):
        footer = {"state": "idle", "model": "Example", "effort": "medium"}
        with patch("loop.agy_state", return_value=footer):
            for suffix in ("", " ?", " Example", " " + MODEL):
                member = {"agent": "agy", "state": command("busy ? 12" + suffix)}
                seen = loop.look(member, None)
                self.assertEqual((seen["state"], seen["quota"]), ("busy", 12))
                if suffix == " " + MODEL:
                    self.assertEqual(seen["model"], MODEL)
                    self.assertNotIn("effort", seen)
                else:
                    self.assertEqual((seen.get("model"), seen.get("effort")), ("Example", "medium"))

    def test_model_never_substitutes_for_an_idle_pane(self):
        member = {"agent": "agy", "pane": "%10", "state": command("idle ? ? " + MODEL)}
        cfg = {"members": {"m": member}, "meta": {}, "numbered": {"m"}}
        with eng.data() as db:
            loop.value(db, "tmux", ["1", "2"])
        with patch("loop.placed", return_value=cfg), patch("window.server", return_value=["1", "2"]):
            for state in ("busy", "waiting", "gone", "unreadable", "idle"):
                with self.subTest(state=state), patch("loop.agy_state", return_value={"state": state}):
                    self.assertEqual(loop.agy_ready("m", cfg, member), state == "idle")

    def status_text(self, state):
        status = eng.status()
        status["states"] = {next(iter(status["members"])): state}
        return eng.screen(status)

    def test_exact_display_for_external_state_members(self):
        seen = loop.look({"state": command("idle 4200 9 " + MODEL)}, None)
        for agent in (None, "codex", "agy"):
            state = dict(seen, agent=agent)
            with self.subTest(agent=agent):
                self.assertEqual(self.status_text(state).count(MODEL), 1)
                for width in (80, 140):
                    selected = row(state, width)
                    panel = dash.panel(("", "Members", "blue", "", [selected]), 1, width, 2, False)
                    self.assertIn(MODEL, dash.plain(panel))
                    self.assertIn(MODEL, selected.details)
                    self.assertIn("🔋  9%", dash.plain(panel))

    def test_selected_member_at_80_columns(self):
        state = loop.asked(command("idle 4200 9 " + MODEL))
        with eng.data() as db:
            loop.value(db, "states", {"ada": state})
        data = dash.snapshot()
        data["names"]["ada"] = "Example User"
        nav = dash.Navigation()
        nav.selected["Members"] = "ada"
        frame = dash.picture(data, 80, 10, 100, nav)
        member = next(t for row in frame for t, colour in row if colour == "focus" and "Example User" in t)
        self.assertIn(MODEL, member)
        self.assertIn("🔋  9%", member)

    def test_safe_long_model(self):
        seen = loop.asked(command("idle 4200 9 Example\x1b[2J\x07\nextra " + "x" * 100))
        selected = row(seen, 80)
        text = self.status_text(seen)
        member = "".join(t for t, _ in selected)
        for output in (text, member, " ".join(selected.details)):
            self.assertIn("Example", output)
            for control in ("\x1b", "\x07", "\nextra"):
                self.assertNotIn(control, output)
        self.assertIn("x" * 100, text)
        self.assertIn("x" * 100, " ".join(selected.details))
        self.assertIn("🔋  9%", dash.cut(member, 80))

    def test_native_model_in_status_and_wide_dashboard(self):
        native = {"model": "claude-sample", "used": 4200, "state": "idle"}
        self.assertIn("claude-sample", self.status_text(native))
        self.assertNotIn("sample", "".join(t for t, _ in row(native, 80)))
        self.assertIn("sample", "".join(t for t, _ in row(native, 140)))
        self.assertNotIn("claude-", "".join(t for t, _ in row(native, 140)))
