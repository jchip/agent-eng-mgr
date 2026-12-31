"""Unsent text in a Codex input is not an open dialog. Only its kind is known, never the text."""
import json
import unittest
from unittest.mock import patch

from test_ctx import FakeLive
from test_eng import eng
from agents.codex import codex_state, observe
from domain.values import ActionKind, FixedLine
import dash
import loop

RUN = str(FixedLine(ActionKind.NEXT, "sample", program="/srv/example/tool/eng/eng.py", folder="/srv/example/project/.temp/eng-mgr"))
FOOTER = "  gpt-0.1-sample high · Context 62% left"
SECRET = "a private sentence"
MENU = "  Example approval\n\n› 1. Yes, proceed (y)\n  2. No, continue (esc)\n\n  Press enter to confirm or esc to cancel"


def screen(*draft, footer=FOOTER, marker="›", height=43, width=190):
    """A full pane: a finished answer, the input and the status row. Returns text and the cursor row."""
    body = [f"{marker} {draft[0]}", *draft[1:], "", footer]
    rows = ["• Example answer", *[""] * (height - 1 - len(body)), *body]
    assert len(rows) == height and max(map(len, rows)) <= width
    return "\n".join(rows), height - len(body)


def kind(*draft, **more):
    text, y = screen(*draft, **more)
    seen = observe(text, y, 2 + len(draft[0]), 0)
    return seen["state"], seen.get("draft")


class UnsentText(unittest.TestCase):
    def test_a_complete_run_line_in_a_190_by_43_pane(self):
        text, y = screen(RUN)
        self.assertEqual((len(text.split("\n")), len(RUN) < 188), (43, True))
        self.assertEqual(observe(text, y, 2 + len(RUN), 0),
                         {"state": "waiting", "draft": "command", "model": "gpt-0.1-sample", "effort": "high", "context_left": 62})

    def test_one_project_name_and_wrapped_lines(self):
        words = RUN.split(" ")
        for draft in ((f"(sample) {RUN}",), (" ".join(words[:3]), "  " + " ".join(words[3:])), (RUN[:50], "  " + RUN[50:]),
                      ("(sample) " + " ".join(words[:2]), "  " + words[2][:12], "  " + words[2][12:] + " " + " ".join(words[3:]))):
            with self.subTest(draft=draft):
                self.assertEqual(kind(*draft), ("waiting", "command"))

    def test_other_text_is_an_ordinary_draft(self):
        for draft in (SECRET, "please " + RUN, RUN + " now", RUN + ";ls", RUN[:-7], RUN.replace("next", "approve"), RUN.replace("Run:", "run:"),
                      RUN.replace("python3", "python"), f"(a) (b) {RUN}", f"(two words) {RUN}", f"() {RUN}", f"(sample){RUN}", "/clear", "/compact"):
            with self.subTest(draft=draft):
                self.assertEqual(kind(draft), ("waiting", "text"))
        self.assertEqual(kind(RUN, "  and more"), ("waiting", "text"))
        self.assertEqual(kind(RUN, marker="!"), ("waiting", "text"))

    def test_dialogs_and_unproven_screens_get_no_draft_kind(self):
        self.assertEqual(observe(MENU, 2, 0, 0), {"state": "waiting"})
        self.assertEqual(observe("• Text\n\n› " + RUN + "\n\n" + MENU, 6, 0, 0), {"state": "waiting"})
        self.assertEqual(kind("1. Allow once", "  2. Always allow"), ("waiting", None))
        self.assertEqual(kind("Pick one", "  2. Always allow"), ("waiting", None))
        for draft in (RUN, SECRET):
            self.assertEqual(kind(draft, footer="  enter to select"), ("waiting", None))
        self.assertEqual(kind("Ask Codex to do anything"), ("waiting", None))

    def test_busy_hints_do_not_hide_unsent_commands_or_text(self):
        for hint in ("esc to interrupt", "tab to queue message"):
            footer = FOOTER + " · " + hint
            with self.subTest(hint=hint):
                self.assertEqual(kind("", footer=footer), ("busy", None))
                self.assertEqual(kind(RUN, footer=footer), ("waiting", "command"))
                self.assertEqual(kind("", "  continued", footer=footer), ("waiting", "text"))
                self.assertEqual(kind("", marker="!", footer=footer), ("waiting", "text"))

    def test_running_hint_at_the_empty_prompt_does_not_hide_a_continuation(self):
        text = "• Working (7s • esc to interrupt)\n\n› Ask Codex to do anything\n\n  custom footer"
        self.assertEqual(observe(text, 2, 2, 0)["state"], "busy")
        self.assertEqual(observe(text, 2, 26, 0)["state"], "waiting")
        self.assertEqual(observe(text, 4, 2, 0)["state"], "waiting")
        self.assertEqual(observe(text.replace("› Ask Codex to do anything", "› draft"), 2, 2, 0)["state"], "waiting")

    def test_busy_and_idle_have_no_draft_kind(self):
        text, y = screen("")
        self.assertEqual(observe(text, y, 2, 0).get("draft"), None)

        def tmux(cfg, command, *args):
            text, y = screen(SECRET)
            return f"{y} 20 0 0 190 0" if command == "display-message" else text
        for state in ("idle", "busy", "waiting"):
            with self.subTest(state=state), patch("agents.codex._identity", return_value={"state": state}):
                seen = codex_state(tmux, {}, "%1", observe_frame=lambda *a: None)
                self.assertEqual((seen["state"], seen.get("draft")), (state, "text" if state == "waiting" else None))
                self.assertNotIn(SECRET, json.dumps(seen))


class Shown(FakeLive):
    def shows(self, **seen):
        self.set("ada", "waiting", ago=300, **seen)
        self.round()
        snapshot = dash.snapshot()
        alarm = [str(row) for row in dash.lead_part(snapshot, self.now)[4] if "💬" in str(row)]
        with eng.data() as db:
            told = [n["text"] for n in loop.judge(db, eng.team(), loop.value(db, "states"), self.now) if n["key"].startswith("waiting ada")]
        self.assertEqual(len(told), 1)
        return snapshot["plain"]["ada"], alarm, told[0]

    def test_status_dashboard_and_notice_name_the_reason_and_type_nothing(self):
        self.add(only=["ada"])
        for draft, words in (("command", "an unsent AEM command in its input"), ("text", "an unsent draft in its input")):
            with self.subTest(draft=draft):
                plain, alarm, told = self.shows(draft=draft)
                self.assertRegex(plain, rf"^waits with {words}, since ")
                self.assertEqual(len(alarm), 1)
                self.assertIn(f"has {words}", alarm[0])
                self.assertIn(f"It has {words}. AEM types nothing to it", told)
                self.assertNotIn("dialog", plain + alarm[0] + told)
        for more in ({}, {"draft": "other"}):
            plain, alarm, told = self.shows(**more)
            self.assertRegex(plain, "^waits for an open dialog, since ")
            self.assertIn("has an open dialog in its window", alarm[0])
            self.assertIn("a question may be open", told)
        self.assertEqual(self.typed_to(), [])

    def test_a_dialog_after_a_draft_starts_its_own_wait(self):
        def since(**seen):
            self.states[eng.team()["members"]["ada"]["pane"]] = dict(state="waiting", since=None, used=0, session="s", **seen)
            self.round(30)
            with eng.data() as db:
                return loop.value(db, "states")["ada"]["since"]
        first = since(draft="text")
        self.assertEqual(since(draft="text"), first)
        self.assertGreater(since(), first)


if __name__ == "__main__":
    unittest.main()
