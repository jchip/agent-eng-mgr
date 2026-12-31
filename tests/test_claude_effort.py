"""Claude effort from synthetic transcript records and private panes."""
from contextlib import redirect_stdout
import io
from itertools import product
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from test_eng import eng
import test_window
from agents import claude_probe
from views.cells import cells
from test_dashboard_views import selected_row
import dash
import loop
import window


def answer(minute, model="claude-sample", **fields):
    return {"type": "assistant", "timestamp": f"2026-01-01T00:{minute:02}:00Z",
            "message": {"model": model, "usage": {"input_tokens": 4200}, "content": []}, **fields}


class TranscriptEffort(unittest.TestCase):
    def read(self, *rows):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "sample.jsonl")
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))
            return loop.last_step(path)

    def test_uses_only_known_levels_with_the_effective_level_first(self):
        for level in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(level=level):
                self.assertEqual(self.read(answer(0, effort=level)).get("effort"), level)
                self.assertEqual(self.read(answer(0, effort="bad", perTurnEffort=level)).get("effort"), level)
        for value in (None, "auto", "ultracode", "HIGH", "high\n", 10, True, {"level": "high"}, ["high"]):
            with self.subTest(value=value):
                self.assertEqual(self.read(answer(0, effort="medium", perTurnEffort=value)).get("effort"), "medium")
                self.assertNotIn("effort", self.read(answer(0, effort=value, perTurnEffort=value)))
        self.assertEqual(self.read(answer(0, effort="low", perTurnEffort="max")).get("effort"), "max")

    def test_newest_model_and_effort_survive_transcript_noise(self):
        tool_result = answer(3, "claude-result", type="user", effort="low")
        tool_result["message"]["content"] = [{"type": "tool_result", "content": "generic result"}]
        known = answer(1, "claude-current", effort="high")
        known["message"]["content"] = [{"type": "tool_use", "name": "sample"}]
        noise = (answer(2, "<synthetic>", perTurnEffort="max"), tool_result,
                 answer(4, "claude-child", effort="low", isSidechain=True),
                 answer(5, "claude-meta", effort="low", isMeta=True), answer(6, None, effort="max"))
        got = self.read(answer(0, "claude-earlier", effort="medium"), known, *noise)
        self.assertEqual((got.get("model"), got.get("effort")), ("claude-current", "high"))

    def test_newer_answer_without_top_level_effort_does_not_inherit_it(self):
        newer = answer(1, "claude-next")
        newer["message"].update(effort="high", perTurnEffort="max")
        newer["message"].pop("usage")
        got = self.read(answer(0, "claude-earlier", effort="medium"), newer)
        self.assertEqual(got.get("model"), "claude-next")
        self.assertNotIn("effort", got)

    def test_compact_keeps_the_latest_model_reading_and_the_new_context(self):
        compact = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"postTokens": 123}}
        prompt = {"type": "user", "timestamp": "2026-01-01T00:02:00Z", "message": {"content": "continue"}}
        got = self.read(answer(0, effort="medium"), compact, prompt)
        self.assertEqual((got.get("model"), got.get("effort"), got["used"]), ("claude-sample", "medium", 123))
        self.assertNotIn("cache_ends", got)


class ClaudeEffortViews(test_window.Windows):
    def session(self, pane):
        return claude_probe.registration(claude_probe.sessions, pane, window.seats(eng.team()))["sessionId"]

    def record(self, pane, *rows, project="x"):
        path = Path(self.dir, ".claude", "projects", project, self.session(pane) + ".jsonl")
        path.parent.mkdir(exist_ok=True)
        with path.open("a") as transcript:
            for row in rows:
                transcript.write(json.dumps(row) + "\n")

    def status(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            eng.main(["status", *args])
        return out.getvalue()

    def show_rows(self, data):
        with patch("dash.snapshot", return_value=data), patch("dash.member_window", return_value=None):
            for (layout, keys), width in product((("A", b"LL"), ("C", b"")), (40, 80, 140)):
                with self.subTest(layout=layout, width=width):
                    screen = dash.Screen(False)
                    screen.keys(keys)
                    self.assertEqual(screen.nav.layout, layout)
                    for key, label, level in ((("lead", "lead"), "sample-lead", "xhigh"), ("ada", "sample-member", "low")):
                        line = selected_row(screen.lines(width, 24))
                        self.assertLessEqual(cells(line), width)
                        self.assertIn("🧠   4k", line)
                        if key != "ada":
                            self.assertIn("0 unread", line)
                        if width >= 80:
                            self.assertIn(label, line)
                            self.assertIn(" " + level, line)
                        screen.keys(b" ")
                        self.assertEqual(screen.nav.popup.key, key)
                        self.assertIn("Effort   " + level, dash.plain(screen.lines(width, 24)))
                        screen.keys(b"\x1b\x1b[B")

    def test_effort_reaches_both_views_and_disappears_on_next_turn_or_new_session(self):
        lead = self.window("lead")
        self.settings(lambda c: c["meta"].update(lead_panes={"lead": lead}, lead_agents={"lead": "claude"}))
        self.record(lead, answer(0, "claude-sample-lead-" + "x" * 90, effort="high", perTurnEffort="xhigh"))
        member = self.pane()
        self.record(member, answer(0, "claude-sample-member", effort="low"))
        self.round()
        data = json.loads(self.status("--json"))
        self.assertEqual(data["states"]["ada"].get("effort"), "low")
        self.assertEqual(data["lead_context"]["lead"].get("effort"), "xhigh")
        self.assertIn("claude-sample-member low", self.status())
        self.assertIn(data["lead_context"]["lead"]["model"] + " xhigh", self.status())
        self.show_rows(dash.snapshot())

        session = self.session(member)
        self.tmux("send-keys", "-t", member, "/clear", "Enter")
        self.until(lambda: self.session(member) != session)
        self.record(lead, answer(1, "claude-sample-next"))
        self.round()
        data = json.loads(self.status("--json"))
        self.assertEqual(data["states"]["ada"].get("model"), "claude-sample-member")
        self.assertNotIn("effort", data["states"]["ada"])
        self.assertEqual(data["lead_context"]["lead"], {"model": "claude-sample-next"})
        self.assertNotIn(" low", self.status())
        self.assertNotIn(" xhigh", self.status())

        self.record(lead, answer(2, "claude-sample-next", effort="max"))
        self.round()
        self.assertEqual(json.loads(self.status("--json"))["lead_context"]["lead"]["effort"], "max")
        session = self.session(lead)
        self.tmux("send-keys", "-t", lead, "/clear", "Enter")
        self.until(lambda: self.session(lead) != session)
        self.round()
        self.assertNotIn("lead", json.loads(self.status("--json"))["lead_context"])

    def test_latest_answer_wins_across_files_in_the_same_session(self):
        pane = self.pane()
        self.record(pane, answer(1, "claude-latest"))
        self.record(pane, answer(0, "claude-stale", effort="max"), project="other")
        find = claude_probe.glob.glob
        with patch.object(claude_probe.glob, "glob", side_effect=lambda pattern: sorted(find(pattern), reverse=True)):
            self.round()
        seen = eng.status()["states"]["ada"]
        self.assertEqual(seen.get("model"), "claude-latest")
        self.assertNotIn("effort", seen)
