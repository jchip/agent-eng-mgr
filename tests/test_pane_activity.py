"""Prompt evidence from local, synthetic pane frames."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import adapters
from agents.agy import _agy_merge
from domain.values import ActionKind, FixedLine
from test_codex_startup_art import WIDTH, screen


NEXT = FixedLine(ActionKind.NEXT, "member", program="/sample/eng.py", folder="/sample/team")
SAVE = FixedLine(ActionKind.SAVE, "member", program="/sample/eng.py", folder="/sample/team")
RULE = "─" * WIDTH
HEADER = {"codex": (">_ Example client", "~/sample", "Local  ⌃x b cycle"), "agy": ("New chat",)}


def turn(agent, text, style=None):
    if agent == "codex":
        mark, prefix, default = "› ", (), "1;2"
    else:
        mark, prefix, default = "> ", ("─" * 60,), "1;34"
    row = mark + text
    style = default if style is None else style
    return (*prefix, row, ""), (*prefix, f"\x1b[{style}m{row}\x1b[0m" if style else row, "")


def pane(agent, history=(), *, styled=None, draft="", context=100, scrolled=0, mode=0, foreground="agy",
         draft_style="", approval=False):
    styled = history if styled is None else styled
    if agent == "codex":
        cursor = len(history)
        tail = ("› " + draft, "", f"  gpt-0.1-sample · Context {context}% left · ? for shortcuts")
        where = f"{cursor} 2 {mode} 0 {WIDTH} {scrolled}"
    else:
        cursor = len(history) + 1
        tail = (RULE, "> " + draft, RULE, "? for shortcuts    Sample Model · medium")
        where = f"{cursor} 2 {mode} 0 {foreground}\t{scrolled}"
    if approval:
        confirm = "Press enter to confirm or esc to cancel"
        tail = ("› 1. Yes, proceed", "  2. No, cancel", "", confirm) if agent == "codex" else (*tail, confirm)

    def tmux(cfg, command, *args):
        if command == "display-message":
            return where
        if "-e" in args:
            row = cursor - len(history)
            active = (*tail[:row], f"\x1b[{draft_style}m{tail[row]}\x1b[0m", *tail[row + 1:]) if draft_style else tail
            return "\n".join((*styled, *active)) + "\n"
        return "\n".join((*history, *tail)) + "\n"

    return adapters.adapter(agent).probe(tmux, {"meta": {}}, "%1")


class PaneActivity(unittest.TestCase):
    def test_only_a_visible_session_start_can_prove_empty_history(self):
        for agent, header in HEADER.items():
            with self.subTest(agent=agent):
                for context in (0, 17, 100):
                    self.assertIs(pane(agent, header, context=context)["user_prompt"], False)
                    self.assertNotIn("user_prompt", pane(agent, context=context))
                    self.assertNotIn("user_prompt", pane(agent, header, context=context, scrolled=1))
                draft = pane(agent, header, draft="Draft work", draft_style="1;2")
                self.assertEqual(draft["state"], "waiting")
                self.assertNotIn("user_prompt", draft)

    def test_verified_startup_art_is_not_transcript_history(self):
        history = screen()[:39]
        self.assertIs(pane("codex", history)["user_prompt"], False)
        history[20] += "x"
        self.assertNotIn("user_prompt", pane("codex", history))

    def test_submitted_work_wins_over_later_housekeeping_and_current_draft(self):
        for agent, header in HEADER.items():
            with self.subTest(agent=agent):
                work, styled_work = turn(agent, "Review the sample")
                next_, styled_next = turn(agent, NEXT)
                resume, styled_resume = turn(agent, "/resume")
                observed = pane(agent, (*header, *work, *next_, *resume), draft="Draft work",
                                styled=(*header, *styled_work, *styled_next, *styled_resume))
                self.assertEqual(observed["state"], "waiting")
                self.assertIs(observed["user_prompt"], True)
                self.assertNotIn("Review the sample", repr(observed))
                self.assertIs(pane(agent, work, styled=styled_work, scrolled=10)["user_prompt"], True)
                self.assertIs(pane(agent, header)["user_prompt"], False)

    def test_fixed_only_history_needs_complete_exact_lines(self):
        for agent, header in HEADER.items():
            with self.subTest(agent=agent):
                next_, styled_next = turn(agent, NEXT)
                save, styled_save = turn(agent, SAVE)
                resume, styled_resume = turn(agent, "/resume")
                self.assertIs(pane(agent, (*header, *next_, *save, *resume),
                                   styled=(*header, *styled_next, *styled_save, *styled_resume))["user_prompt"], False)
                self.assertNotIn("user_prompt", pane(agent, next_, styled=styled_next))
                self.assertNotIn("user_prompt", pane(agent, (*header, *next_, "  Unclassified history"),
                                                     styled=(*header, *styled_next, "  Unclassified history")))
                self.assertNotIn("user_prompt", pane(agent, (*header, *next_[:-1], "  continuation"),
                                                     styled=(*header, *styled_next[:-1], "  continuation")))
                truncated, styled_truncated = turn(agent, "Run: python3 /sample/eng.py")
                rest = "  next --dir /sample/team --from member"
                self.assertNotIn("user_prompt", pane(agent, (*header, *truncated[:-1], rest),
                                                     styled=(*header, *styled_truncated[:-1], rest)))
                for prompt in (str(NEXT) + " please", "Use this command " + str(SAVE), "/resume and clean up"):
                    plain, styled = turn(agent, prompt)
                    self.assertIs(pane(agent, (*header, *plain), styled=(*header, *styled))["user_prompt"], True)

    def test_a_labelled_line_is_fixed_only_in_codex(self):
        for text, codex in ((f"(example) {NEXT}", False), (f"({'a' * 41}) {NEXT}", True), (f"(two words) {NEXT}", True),
                            (f"(example) (example) {NEXT}", True), (f"(example) {NEXT} please", True), ("(example)", True),
                            ("(example) /clear", True), ("(example) Run: rm", True)):
            for agent, header in HEADER.items():
                with self.subTest(text=text, agent=agent):
                    plain, styled = turn(agent, text)
                    seen = pane(agent, (*header, *plain), styled=(*header, *styled))["user_prompt"]
                    self.assertIs(seen, codex if agent == "codex" else True)
        header = HEADER["codex"]                # a pane that got narrower later wraps the line
        cut, styled = turn("codex", "(example) Run: python3 /sample/eng.py")
        rest = "  next --dir /sample/team --from member"
        self.assertNotIn("user_prompt", pane("codex", (*header, *cut[:-1], rest), styled=(*header, *styled[:-1], rest)))

    def test_quoted_prose_and_changed_style_capture_are_not_user_prompts(self):
        for agent, header in HEADER.items():
            with self.subTest(agent=agent):
                plain, styled = turn(agent, "Quoted prose", style="")
                self.assertNotIn("user_prompt", pane(agent, (*header, *plain), styled=(*header, *styled)))
                _, styled = turn(agent, "A different frame")
                self.assertNotIn("user_prompt", pane(agent, (*header, *plain), styled=(*header, *styled)))
                _, styled = turn(agent, "Quoted prose", style="38;2;1;2;3")
                self.assertNotIn("user_prompt", pane(agent, (*header, *plain), styled=(*header, *styled)))
                # An indented lookalike belongs to rendered output, not a submitted row.
                quoted = ("  › Quoted prose" if agent == "codex" else "  > Quoted prose",)
                self.assertNotIn("user_prompt", pane(agent, (*header, *quoted)))
        plain, styled = turn("agy", "Quoted prose")
        self.assertNotIn("user_prompt", pane("agy", plain[1:], styled=styled[1:]))

    def test_activity_does_not_bypass_confirmation_copy_mode_or_foreground_checks(self):
        for agent in HEADER:
            with self.subTest(agent=agent):
                plain, styled = turn(agent, "Review the sample")
                # agy also marks an explicit block, so that saved signals cannot give the pane a state.
                blocked = {"state": "unreadable", **({"_blocked": True} if agent == "agy" else {})}
                self.assertEqual(pane(agent, plain, styled=styled, mode=1), blocked)
                self.assertEqual(pane(agent, plain, styled=styled, approval=True), {"state": "waiting"})
        self.assertEqual(pane("agy", ("New chat",), foreground="sh"), {"state": "unreadable", "_blocked": True})
        for foreground in ("agy extra", "agy\t0"):             # fields that cannot be read at all, so no marker
            self.assertEqual(pane("agy", ("New chat",), foreground=foreground), {"state": "unreadable"})

    def test_agy_member_keeps_prompt_evidence_from_a_different_model(self):
        plain, styled = turn("agy", "Review the sample")
        observed = pane("agy", plain, styled=styled)
        asked = Mock(return_value={"state": "busy", "model": "Other", "used": 20000})
        selected = adapters.adapter("agy")
        io = adapters.ProbeIO(None, None, {"agy": lambda cfg, pane: observed})
        self.assertEqual(selected.member(io, dict, asked, {"pane": "%1", "state": ["state"]}, None),
                         {"state": "busy", "model": "Other", "used": 20000, "user_prompt": True})
        self.assertNotIn("user_prompt", _agy_merge({"state": "busy"}, {"state": "waiting"}))
