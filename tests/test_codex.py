import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.codex import observe


class CodexObservation(unittest.TestCase):
    def test_idle_with_model_and_context_in_footer(self):
        text = "• Example response\n\n›\n\n  GPT-0.1 Sample high · Context 82% left\n\n"
        self.assertEqual(observe(text, 2, 2, False),
                         {"state": "idle", "model": "gpt-0.1-sample", "effort": "high", "context_left": 82})

    def test_effort_is_separate_from_named_model_and_speed_flags(self):
        for level in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"):
            with self.subTest(level=level):
                text = f"›\n\n  Model: GPT-0.1 Sample fast {level.upper()} priority · Context 0% left"
                self.assertEqual(observe(text, 0, 2, False),
                                 dict(state="idle", model="gpt-0.1-sample", effort=level, context_left=0))

    def test_missing_or_ambiguous_effort_does_not_affect_detection(self):
        for suffix in ("", " flex", " fast priority", " low high", " high · gpt-0.1-sample low",
                       " low\n  gpt-0.1-sample high", " · high", " high · gpt-0.1-sample"):
            with self.subTest(suffix=suffix):
                text = f"› draft\n\n  gpt-0.1-sample{suffix} · ? for shortcuts"
                self.assertEqual(observe(text, 0, 2, False), dict(state="waiting", draft="text", model="gpt-0.1-sample"))
        conflict = "›\n\n  gpt-0.1 high · gpt-0.2 high"
        self.assertEqual(observe(conflict, 0, 2, False), {"state": "unreadable"})
        self.assertEqual(observe("›\n  gpt-0.1 high", 0, 2, False), {"state": "waiting"})

    def test_shortcuts_identify_empty_composer_with_placeholder(self):
        text = "  › Ask Codex to do anything\n\n    ? for shortcuts                        100% context left"
        self.assertEqual(observe(text, 0, 4, False), {"state": "idle", "context_left": 100})

    def test_double_angle_prompt_with_ultra_effort_and_separate_hint(self):
        text = "» Ask Codex to do anything\n\n  gpt-0.1-sample ultra\n  ? for shortcuts"
        self.assertEqual(observe(text, 0, 2, False), {"state": "idle", "model": "gpt-0.1-sample", "effort": "ultra"})

    def test_busy_from_nearby_status_or_interrupt_footer(self):
        status = "• Working (7s • esc to interrupt)\n\n›"
        self.assertEqual(observe(status, 2, 2, False), {"state": "busy"})
        self.assertEqual(observe(status + "\n\n  ? for shortcuts", 2, 2, False), {"state": "busy"})
        footer = "›\n\n  gpt-0.1-sample · Context 0% left\n  esc to interrupt"
        self.assertEqual(observe(footer, 0, 2, False),
                         {"state": "busy", "model": "gpt-0.1-sample", "context_left": 0})

    def test_running_status_above_tip_and_status_footer(self):
        text = ("• Working (3m 31s • esc to interrupt) · 1 background terminal running\n"
                "  └ Tip: sample\n\n\n"
                "› Ask Codex to do anything\n\n"
                "  GPT-0.1 Sample high · folder · main · Context 72% left\n"
                "  ← for agents · ? for shortcuts")
        self.assertEqual(observe(text, 4, 2, False),
                         {"state": "busy", "model": "gpt-0.1-sample", "effort": "high", "context_left": 72})

    def test_compacting_context_with_and_without_tip(self):
        for elapsed, tip, prompt in (("30s", "", "›"), ("1m 2s", "\n  └ Tip: help", "› Ask Codex to do anything")):
            with self.subTest(tip=tip):
                above = f"• Compacting context ({elapsed} • esc to interrupt)\n  └ Making room to continue.{tip}\n\n\n"
                text = above + prompt + "\n\n  Context 7% left · ? for shortcuts"
                self.assertEqual(observe(text, above.count("\n"), 2, False),
                                 {"state": "busy", "context_left": 7})

    def test_compaction_needs_adjacent_status_and_exact_detail(self):
        status = "• Compacting context (30s • esc to interrupt)"
        detail = "  └ Making room to continue."
        for above in (status + "\n  └ example", status + "\n\n" + detail,
                      status + "\n" + detail + "\nExample response", status + "\n" + detail + "\n\n",
                      status + "\n" + detail + "\n\n  └ Tip: help", "• Compacting context\n" + detail,
                      "• Working (30s • esc to interrupt)\n" + detail, status + " · example\n" + detail):
            with self.subTest(above=above):
                text = above + "\n\n›\n\n  ? for shortcuts"
                self.assertEqual(observe(text, above.count("\n") + 2, 2, False), {"state": "idle"})

    def test_compaction_does_not_hide_drafts(self):
        above = "• Compacting context (30s • esc to interrupt)\n  └ Making room to continue.\n\n"
        for draft in ("› example", "›\n  example", "!"):
            with self.subTest(draft=draft):
                self.assertEqual(observe(above + draft + "\n\n  Context 7% left", 3, 2, False),
                                 {"state": "waiting", "draft": "text", "context_left": 7})

    def test_running_status_above_terminal_detail_and_optional_tip(self):
        status = "• Waiting for background terminal (10m 23s • esc to interrupt) · 1 background terminal running\n"
        footer = "\n\n› Ask Codex to do anything\n\n  GPT-0.1 Sample high · Context 42% left\n  ← for agents · ? for shortcuts"
        for decoration in ("  └ example command", "  └ example command\n  └ Tip: help"):
            with self.subTest(decoration=decoration):
                text = status + decoration + footer
                self.assertEqual(observe(text, text.splitlines().index("› Ask Codex to do anything"), 2, False),
                                 {"state": "busy", "model": "gpt-0.1-sample", "effort": "high", "context_left": 42})

    def test_wide_terminal_status_above_detail_and_tip(self):
        status = "• Waiting for background terminal (10m 23s • esc to interrupt) · 1 background terminal running · /ps to view · /stop to close"
        footer = ("\n  └ example command\n  └ Tip: help\n\n› Ask Codex to do anything\n\n"
                  "  GPT-0.1 Sample high · Context 42% left\n  ← for agents · ? for shortcuts")
        for line in (status, status.replace("1 background terminal", "2 background terminals")):
            with self.subTest(line=line):
                self.assertEqual(observe(line + footer, 4, 2, False),
                                 {"state": "busy", "model": "gpt-0.1-sample", "effort": "high", "context_left": 42})
        self.assertEqual(observe(status + " · ordinary chat" + footer, 4, 2, False)["state"], "idle")

    def test_terminal_detail_cannot_bridge_chat_or_blank_lines(self):
        status = "• Working (7s • esc to interrupt) · 1 background terminal running\n"
        footer = "\n\n› Ask Codex to do anything\n\n  ? for shortcuts"
        for middle in ("Ordinary response\n  └ example command", "\n  └ example command",
                       "  └ example command\nOrdinary response\n  └ Tip: help",
                       "  └ first\n  └ second\n  └ Tip: help"):
            with self.subTest(middle=middle):
                text = status + middle + footer
                self.assertEqual(observe(text, text.splitlines().index("› Ask Codex to do anything"), 2, False),
                                 {"state": "idle"})

    def test_earlier_chat_with_status_shape_does_not_make_pane_busy(self):
        text = ("• Working (3m 31s • esc to interrupt)\n\n"
                "  └ Tip: sample\n\n\n"
                "› Ask Codex to do anything\n\n  ? for shortcuts")
        self.assertEqual(observe(text, 5, 2, False), {"state": "idle"})

    def test_approval_needs_choices_and_confirm_footer(self):
        choices = "Example approval\n\n› 1. Yes, proceed (y)\n  2. No, continue (esc)\n\n"
        confirm = "  Press enter to confirm or esc to cancel\n"
        self.assertEqual(observe(choices + confirm, 2, 0, False), {"state": "waiting"})
        self.assertEqual(observe(choices, 2, 0, False), {"state": "unreadable"})
        self.assertEqual(observe(confirm, 0, 0, False), {"state": "unreadable"})

    def test_draft_with_cursor_on_first_or_continuation_row(self):
        text = "› Example draft\n  Continued draft\n\n  Context 37% left"
        for y in (0, 1):
            with self.subTest(y=y):
                self.assertEqual(observe(text, y, 2, False), {"state": "waiting", "draft": "text", "context_left": 37})
        self.assertEqual(observe("› Example draft", 0, 5, False), {"state": "waiting"})
        self.assertEqual(observe("›\n\n  ? for shortcuts", 0, 3, False), {"state": "waiting", "draft": "text"})

    def test_home_position_and_shortcuts_do_not_hide_a_draft(self):
        text = "› Example draft\n\n  Context 37% left\n  ? for shortcuts"
        self.assertEqual(observe(text, 0, 2, False), {"state": "waiting", "draft": "text", "context_left": 37})

    def test_draft_continuation_cannot_supply_footer_fields(self):
        text = "› Example draft\n  gpt-0.1-sample · Context 20% left"
        self.assertEqual(observe(text, 0, 2, False), {"state": "waiting"})
        text = "› Example draft · gpt-0.1-sample · Context 20% left"
        self.assertEqual(observe(text, 0, 2, False), {"state": "waiting"})

    def test_chat_cannot_supply_model_context_or_state(self):
        chat = ("• Working (7s • esc to interrupt)\n"
                "gpt-0.1-sample · Context 42% left\n"
                "Press enter to confirm or esc to cancel\n"
                "Example response (esc to interrupt)\n\n")
        self.assertEqual(observe(chat + "›\n\n  ? for shortcuts", 5, 2, False), {"state": "idle"})
        self.assertEqual(observe(chat + "›", 5, 2, False), {"state": "unreadable"})
        self.assertEqual(observe("›\n\n  ? for shortcuts\nExample response", 0, 2, False),
                         {"state": "unreadable"})

    def test_out_of_range_and_conflicting_metadata_are_omitted(self):
        text = "›\n\n  gpt-0.1-sample · gpt-0.2-sample · Context 101% left"
        self.assertEqual(observe(text, 0, 2, False), {"state": "unreadable"})
        self.assertEqual(observe(text + " · ? for shortcuts", 0, 2, False), {"state": "idle"})

    def test_missing_or_unusable_capture(self):
        self.assertEqual(observe(None, 0, 0, False), {"state": "gone"})
        text = "›\n\n  ? for shortcuts"
        for args in (("", 0, 0, False), ("ready", 0, 0, False), (text, 0, 2, True),
                     (text, -1, 2, False), (text, 0, 1, False), (text, 2, 2, False)):
            with self.subTest(args=args):
                self.assertEqual(observe(*args), {"state": "unreadable"})
