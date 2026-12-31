"""Synthetic plain tmux captures for the agy observer."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.agy import agy_state, observe
from agents.agy_delivery import Capture


RULE = "─" * 100
AUTO_TEXT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
AUTO_FOOTER = "? for shortcuts    auto · Example Model · high"


def cancel(suffix=""):
    return "esc to cancel" + ("auto · Example Model · high" + suffix).rjust(len(RULE) - len("esc to cancel"))


ACTIVE = cancel()
TASK_ROW = "  ● [14:13:07] sample running"
TASKS = cancel(" · 1 task(s) · /tasks")
NEEDS_YOU = cancel(" · ⚑ 1 needs you · alt+[ agents")
GRANT = "\n".join(("Tool", RULE, "tool:manage_task", "Grant requested permission?",
                   "> 1. Yes, grant permission", "  2. Yes, always grant for this conversation",
                   "  3. Yes, always grant (save to settings)", "  4. No, deny permission",
                   "  5. No, always deny for this conversation", "  6. No, always deny (save to settings)",
                   "  ↑/↓ Navigate · tab Amend", NEEDS_YOU))

_ROWS = GRANT.split("\n")
SPACED = "\n".join((*_ROWS[:2], "", _ROWS[2], "", *_ROWS[3:10], "", *_ROWS[10:]))


def screen(prompt="> ", footer="? for shortcuts                  Example Model · medium", before=(), after=(),
           divider=RULE):
    return "\n".join((*before, RULE, prompt, divider, footer, *after)), len(before) + 1


def permission(selected=1, footer="esc to cancel                              Example Model · medium"):
    choices = ("Yes, run command", "Yes, allow for this session", "Change the command", "No, cancel")
    items = [f"{'> ' if n == selected else '  '}{n}. {choice}" for n, choice in enumerate(choices, 1)]
    return ["Requesting permission for:", "  echo sample", "", "Run this command?", *items,
            "↑/↓ to navigate · Enter to select", "", footer]


COMMAND = "\n".join((*permission()[:-3], "", "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command", NEEDS_YOU))
PANEL = "\n".join(("Command", RULE, "", COMMAND))


class AgyObservation(unittest.TestCase):
    def test_an_advertisement_in_the_footer_is_no_model(self):
        for label in ("Sponsored: Example Offer · high", "auto · Promoted: Example Offer · high"):
            with self.subTest(label=label):
                text, y = screen(footer="? for shortcuts    " + label)
                self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable"})

    def test_auto_placeholder_needs_a_hint_style_and_same_plain_capture(self):
        text, y = screen(prompt=f"> {AUTO_TEXT}", footer=AUTO_FOOTER, before=("Earlier turn",))
        good = f"\033[94m>\033[39m \033[90m{AUTO_TEXT}\033[39m"
        styled = text.replace(f"> {AUTO_TEXT}", good)
        expected = {"state": "idle", "model": "Example Model", "effort": "high"}
        self.assertEqual(observe(text, y, 2, 0, styled=styled), expected)
        self.assertEqual(observe(text, y, 2, 0, styled=styled.replace("[39m", "[0m")), expected)
        for bad in (None, text, styled.replace("[94m", "[7m"), styled.replace("[90m", "[37m"),
                    styled.replace("[39m", "[22m"), styled.replace("Earlier turn", "Changed turn")):
            with self.subTest(styled=bad):
                self.assertEqual(observe(text, y, 2, 0, styled=bad), {**expected, "state": "waiting"})
        self.assertEqual(observe(text, y, 3, 0, styled=styled)["state"], "waiting")

    def test_auto_placeholder_checks_style_on_the_cursor_row(self):
        prompt = f"> {AUTO_TEXT}"
        text, y = screen(prompt=prompt, footer=AUTO_FOOTER, before=("Earlier\u2028turn\u2028text", prompt))
        good = f"\033[94m>\033[39m \033[90m{AUTO_TEXT}\033[39m"
        self.assertEqual(observe(text, y, 2, 0, styled=text.replace(prompt, good, 1))["state"], "waiting")
        self.assertEqual(observe(text, y, 2, 0, styled=text.replace(prompt, good))["state"], "idle")

    def test_auto_placeholder_requires_unchanged_live_cursor_for_styled_capture(self):
        text, y = screen(prompt=f"> {AUTO_TEXT}", footer=AUTO_FOOTER)
        styled = text.replace(f"> {AUTO_TEXT}", f"\033[94m>\033[39m \033[90m{AUTO_TEXT}\033[39m")
        where = f"{y} 2 0 0 agy\t0"

        def tmux(cfg, verb, *args):
            if verb == "capture-pane":
                return text
            if ";" in args:
                return f"{y} 3 0 0 agy\t0\n{styled}"
            return where + "\n"

        self.assertEqual(agy_state(tmux, {}, "%9"), {"state": "waiting", "model": "Example Model", "effort": "high"})

    def test_model_and_effort_come_from_the_live_footer(self):
        before = ("Active model: Earlier Model · low", "> /model", "Choose a model", "Try Another Model · high",
                  RULE, ">", RULE, "? for shortcuts                  Historical Model · high")
        model = "Example  Model + v2 · Lab (Élan)"
        text, prompt_y = screen(footer=f"  ? for shortcuts                    {model} · medium", before=before)
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "idle", "model": model, "effort": "medium"})

    def test_trimmed_prompt_and_trailing_blank_screen_rows(self):
        text, prompt_y = screen(prompt=">", footer="? for shortcuts    Mixed-Case / Model 7", after=("  ", "", "   "))
        self.assertEqual(observe(text.replace("\n", "\r\n"), prompt_y, 2, 0),
                         {"state": "idle", "model": "Mixed-Case / Model 7"})

    def test_drafts_do_not_look_idle_at_home_or_on_a_wrapped_line(self):
        for prompt, dy, x in (("> draft", 0, 2), (">   ", 0, 2), (">   ", 0, 4),
                              ("> draft\n  continuation", 1, 3), ("> \n  ", 1, 2)):
            with self.subTest(prompt=prompt, dy=dy, x=x):
                text, prompt_y = screen(prompt=prompt)
                self.assertEqual(observe(text, prompt_y + dy, x, 0),
                                 {"state": "waiting", "model": "Example Model", "effort": "medium"})

    def test_current_interrupt_hint_is_busy_but_older_transcript_is_ignored(self):
        active = "Working (5s · esc to interrupt)"
        text, prompt_y = screen(before=(active, "Earlier response", ""))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "idle")
        text, prompt_y = screen(before=(active,))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "busy")
        text, prompt_y = screen(footer="Esc to interrupt                  Example Model · high")
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "busy", "model": "Example Model", "effort": "high"})

    def test_modal_and_ambiguous_input_do_not_look_idle(self):
        dialog = "Press Enter to confirm or Esc to cancel"
        text, prompt_y = screen(after=("Continue?", "1. Yes", "2. No", dialog))
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "waiting"})
        text, prompt_y = screen(before=(dialog,))
        self.assertEqual(observe(text, prompt_y, 2, 0)["state"], "waiting")
        text, prompt_y = screen(prompt=">\nUnexpected row")
        self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "unreadable"})

    def test_no_model_from_unanchored_or_malformed_footers(self):
        cases = (
            ("> ", "Example Model · medium", ()),
            ("> ", "? for shortcuts Example Model · medium", ()),
            ("> ", "? for shortcuts    Example Model · medium   Advertisement", ()),
            ("> ", "? for shortcuts    Example Model ·", ()),
            ("❯ ", "? for shortcuts    Example Model · medium", ()),
            ("> ", "? for shortcuts    Example Model · medium", ("Later transcript",)),
        )
        for prompt, footer, after in cases:
            with self.subTest(prompt=prompt, footer=footer, after=after):
                text, prompt_y = screen(prompt=prompt, footer=footer, after=after)
                self.assertEqual(observe(text, prompt_y, 2, 0), {"state": "unreadable"})

    def test_frame_requires_equal_unbroken_rules_and_an_in_range_cursor(self):
        text, prompt_y = screen()
        cases = ((text.replace(RULE, RULE[:-1], 1), prompt_y, 2),
                 (text.replace(RULE, RULE[:-1] + "x"), prompt_y, 2),
                 (text.replace(RULE, " " + RULE), prompt_y, 2),
                 (text.replace(RULE, "─" * 10), prompt_y, 2),
                 (text.replace(RULE, "─" * 40), prompt_y, 2),
                 (text, prompt_y - 1, 2), (text, prompt_y, 1), (text, prompt_y, len(RULE)),
                 (text, -1, 2), (text, prompt_y, -1), (text, 100, 2))
        for capture, y, x in cases:
            with self.subTest(y=y, x=x, upper=capture.splitlines()[0]):
                self.assertEqual(observe(capture, y, x, 0), {"state": "unreadable"})

    def test_copy_mode_unreadable_and_missing_gone(self):
        text, prompt_y = screen()
        self.assertEqual(observe(text, prompt_y, 2, 1), {"state": "unreadable"})
        self.assertEqual(observe("", 0, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(None, 0, 0, 0), {"state": "gone"})

    def test_builtin_usage_indicators_leave_model_and_effort_intact(self):
        indicator = " ctx 42% ─"
        divider = RULE[:-len(indicator)] + indicator
        for suffix in ("", "  ▇ 82%", "  ▇ 82%(3h)", " · resets 3h", "  ▆ 7% resets 1d 2h"):
            with self.subTest(suffix=suffix):
                footer = "? for shortcuts    Example Model · medium" + suffix
                text, y = screen(footer=footer, divider=divider)
                self.assertEqual(observe(text, y, 2, 0), {"state": "idle", "model": "Example Model", "effort": "medium"})
        text, y = screen(footer="? for shortcuts    Example Model  ▇ 82%(3h)")
        self.assertEqual(observe(text, y, 2, 0), {"state": "idle", "model": "Example Model"})

    def test_stacked_custom_fields_do_not_override_the_builtin(self):
        for padding in ((), ("", "  ")):
            text, y = screen(after=(*padding, "Model: Alternative | Effort: max | Context: 23%", "Quota: 60%"))
            self.assertEqual(observe(text, y, 2, 0), {"state": "idle", "model": "Example Model", "effort": "medium"})
        text, y = screen(after=("", "Example workspace summary"))
        self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable", "model": "Example Model", "effort": "medium"})
        text, y = screen(after=("Model: Alternative (High) | Effort: low",))
        self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable", "model": "Example Model", "effort": "medium"})

    def test_custom_model_fields_use_explicit_labels_and_never_authorize_typing(self):
        cases = (
            ("mOdEl: Example  Model / v2 | eFfOrT: HIGH | Context: 23%", "Example  Model / v2", "high"),
            ("Model: Example Model (High)", "Example Model", "high"),
            ("Model: Example Model (Preview)", "Example Model (Preview)", None),
            ("Context: 37% | Model: Example Model (High) | Effort: HIGH", "Example Model", "high"),
            ("READY | Model: Example Model | Effort: max", "Example Model", "max"),
        )
        indicator = " ctx 42%"
        for footer, model, effort in cases:
            with self.subTest(footer=footer):
                text, y = screen(footer="", after=("", footer), divider=RULE[:-len(indicator)] + indicator)
                expected = {"state": "unreadable", "model": model}
                if effort is not None:
                    expected["effort"] = effort
                self.assertEqual(observe(text, y, 2, 0), expected)

    def test_unknown_conflicting_and_malformed_statuses_are_non_idle(self):
        cases = (
            ("Example Model (High) | Context: 23%", ()),
            ("Try Model: Example Model", ()),
            ("Sponsored: Example Offer | Model: Example Model", ()),
            ("Model: Example Model (High) | Effort: low", ()),
            ("Model: Example Model | Model: Alternative", ()),
            ("Model: Example Model | Effort:", ()),
            ("? for shortcuts    Example Model · medium  ▇ 82%(soon)", ()),
            ("? for shortcuts    Example Model  ▇ 82%(soon)", ()),
            ("? for shortcuts    Example Model · Sponsored", ()),
            ("", ("? for shortcuts    Example Model · medium",)),
            ("Model: Example Model", ("? for shortcuts    Alternative · low",)),
        )
        for footer, after in cases:
            with self.subTest(footer=footer, after=after):
                text, y = screen(footer=footer, after=after)
                self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable"})

    def test_stacked_footer_cannot_revive_an_old_composer_or_hide_a_modal(self):
        text, y = screen(after=("", "Model: Alternative", RULE, "> ", RULE, "Model: Current"))
        self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable"})
        text, y = screen(after=("", "Model: Alternative", "Press Enter to confirm or Esc to cancel", "Quota: 60%"))
        self.assertEqual(observe(text, y, 2, 0), {"state": "waiting"})
        text, y = screen(prompt="> draft", after=("", "Model: Alternative"))
        self.assertEqual(observe(text, y, 2, 0), {"state": "waiting", "model": "Example Model", "effort": "medium"})

    def test_active_auto_cancel_is_busy_and_cannot_authorize_input(self):
        before = ("Earlier Model · low", "⠹ Working", "Tip: Sample hint")
        expected = {"state": "busy", "model": "Example Model", "effort": "high"}
        for prompt in (">", "> "):
            text, y = screen(prompt=prompt, footer=ACTIVE, before=before)

            def tmux(cfg, command, *args):
                return f"{y} 2 0 0 agy" if command == "display-message" else text + "\n  \n"

            self.assertEqual(agy_state(tmux, {}, "%9"), expected)
            capture = Capture((), y, 2, len(RULE), text)
            with self.assertRaises(ValueError):
                capture.idle()
            self.assertIsNone(capture.input_text(capture))

    def test_active_auto_cancel_requires_a_complete_empty_frame_and_valid_label(self):
        text, y = screen(footer=ACTIVE)
        for prompt in ("> draft", ">   ", "> \n  continued", f"> {AUTO_TEXT}"):
            draft, row = screen(prompt=prompt, footer=ACTIVE)
            self.assertEqual(observe(draft, row, 2, 0), {"state": "unreadable"})
        confirm = "Press Enter to confirm or Esc to cancel"
        for bad, row, x in ((confirm + "\n" + text, y + 1, 2), (text, y, 3), (text, y + 2, 0), (text.replace(RULE, RULE[:-1], 1), y, 2),
                            (text.replace(ACTIVE, "extra\n" + ACTIVE), y, 2),
                            (text.replace("  auto", " auto"), y, 2),
                            (text.replace("auto · ", "       "), y, 2),
                            (text.replace("high", "oops"), y, 2),
                            (text.replace("Example Model · high", "Sample Without Level"), y, 2),
                            (text + "\nLater output", y, 2), (ACTIVE, 0, 2)):
            with self.subTest(capture=bad, row=row, x=x):
                self.assertEqual(observe(bad, row, x, 0), {"state": "unreadable"})
        self.assertEqual(observe(text, y, 2, 1), {"state": "unreadable"})
        wide = text.replace("Example Model · high", "Sample 模型 · medium")
        self.assertEqual(observe(wide, y, 2, 0), {"state": "busy", "model": "Sample 模型", "effort": "medium"})

    def test_background_task_is_busy_only_with_matching_row_and_footer(self):
        text, y = screen(footer=TASK_ROW.ljust(len(RULE)), after=(RULE, TASKS))
        self.assertEqual(observe(text, y, 2, 0), {"state": "busy", "model": "Example Model", "effort": "high"})
        with self.assertRaises(ValueError):
            Capture((), y, 2, len(RULE), text).idle()
        for bad in (text.replace("> ", "> draft"), text.replace("●", "x"), text.replace("14:", "24:"),
                    text.replace(TASK_ROW, "history"), text.replace(TASK_ROW, TASK_ROW + "x"),
                    text.replace(RULE + "\n" + TASKS, TASKS),
                    text.replace(RULE + "\n" + TASKS, RULE[:-1] + "\n" + TASKS),
                    text.replace(TASKS, ACTIVE), text.replace("1 task", "0 task"), text.replace("/tasks", "/other"),
                    text.replace("high", "oops"), text.replace(TASK_ROW, "extra\n" + TASK_ROW),
                    screen(footer=TASKS)[0]):
            with self.subTest(capture=bad):
                self.assertEqual(observe(bad, y, 2, 0), {"state": "unreadable"})

    def test_tool_permission_only_at_the_active_menu(self):
        seen = observe(GRANT, 4, 0, 0)
        self.assertEqual((seen["state"], seen.get("model"), seen.get("effort")), ("waiting", "Example Model", "high"))
        for part in ("tool:manage_task", "Grant requested permission?"):
            self.assertIn(part, seen["dialog"])
        self.assertEqual(observe(GRANT.replace("> 1.", "  1.").replace("  6.", "> 6."), 11, 0, 0), seen)
        with self.assertRaises(ValueError):
            Capture((), 4, 0, len(RULE), GRANT).idle()
        for old, new in (("Tool", "Other"), (RULE, "text"), ("tool:", "sample:"), ("Grant", "Old"),
                         ("> 1.", "  1."), ("  3.", "> 3."), ("2.", "3."), ("4. No", "4. Yes"),
                         ("always grant", "sometimes grant"), ("settings", "other"), ("always deny", "always grant"),
                         ("tab Amend", "tab Next"), ("⚑", "●"), ("alt+[", "alt+]"), ("high", "oops"),
                         ("1 needs", "0 needs"), ("auto · ", ""), ("conversation", "other"),
                         ("tool:", "more\ntool:"), ("↑/↓", "> draft\n↑/↓")):
            with self.subTest(old=old):
                self.assertEqual(observe(GRANT.replace(old, new), 4, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe("earlier\n" + GRANT, 0, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(GRANT + "\nmore", 4, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(GRANT, 4, 0, 1), {"state": "unreadable"})

    def test_tool_permission_with_its_exact_blank_rows(self):
        wide = SPACED.replace(RULE, "─" * 160).replace("esc to cancel", "esc to cancel" + " " * 60)
        rows = wide.split("\n")
        self.assertEqual((len(rows), [i for i, row in enumerate(rows) if not row], len(rows[-1])), (15, [2, 4, 12], 160))
        seen = {"state": "waiting", "dialog": "tool:manage_task Grant requested permission?", "model": "Example Model", "effort": "high"}
        self.assertEqual(observe(wide, 14, 159, 0), seen)
        self.assertEqual(observe("earlier\n\n" + wide.replace("\n\n", "\n   \n"), 16, 159, 0), seen)
        self.assertEqual(observe("a\n\nb\n" + GRANT, 14, 99, 0), seen)      # compact, below other blank rows
        with self.assertRaises(ValueError):
            Capture((), 14, 159, 160, wide).idle()
        cases = [rows[:i] + rows[i + 1:] for i in (2, 4, 12)]                   # one blank row is missing
        cases += [rows[:i] + [""] + rows[i:] for i in range(1, 15)]             # or there is one more
        cases += [rows[:i] + ["text"] + rows[i + 1:] for i in (2, 4, 12)]
        cases += [rows[:2] + rows[3:4] + ["", ""] + rows[5:], rows[1:]]         # it is elsewhere, or the title is gone
        cases += [wide.replace(old, new).split("\n") for old, new in (
            ("Tool", "Other"), ("tool:", "sample:"), ("Grant", "Old"), ("> 1.", "  1."), ("4. No", "4. Yes"), ("tab Amend", "tab Next"),
            ("⚑", "●"), ("high", "oops"), ("auto · ", ""))]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(observe("\n".join(case), len(case) - 1, 159, 0), {"state": "unreadable"})
        self.assertEqual(observe("earlier\n" + wide, 0, 0, 0), {"state": "unreadable"})

    def test_tool_permission_with_and_before_always(self):
        text = SPACED.replace("tool:manage_task", "tool:sample_tool")
        for old, new in (("Yes, always grant", "Yes, and always grant"), ("No, always deny", "No, and always deny"),
                         ("for this conversation", "permission for 'sample_tool' in this conversation"),
                         ("(save to settings)", "permission for 'sample_tool' (Persist to settings.json)")):
            self.assertEqual(text.count(old), 2)
            text = text.replace(old, new)
        row = text.count("\n")
        self.assertIn("  2. Yes, and always grant permission for 'sample_tool' in this conversation\n", text)
        self.assertIn("  6. No, and always deny permission for 'sample_tool' (Persist to settings.json)\n", text)
        seen = {"state": "waiting", "dialog": "tool:sample_tool Grant requested permission?", "model": "Example Model", "effort": "high"}
        self.assertEqual(observe(text, row, 0, 0), seen)
        with self.assertRaises(ValueError):
            Capture((), row, 0, len(RULE), text).idle()
        for n in "2356":                                                        # each choice may have the old form
            old = next(line for line in text.split("\n") if line.startswith(f"  {n}."))
            self.assertEqual(observe(text.replace(old, old.replace("and ", "")), row, 0, 0), seen)
            for before, after in ((", and", " and"), (", and", ", or"), ("and ", "and and "), ("and ", "and"), ("and always", "always and"),
                                  ("Yes, and" if n in "23" else "No, and", "and"), ("Yes" if n in "23" else "No", "No" if n in "23" else "Yes")):
                with self.subTest(choice=n, after=after):
                    self.assertIn(before, old)
                    self.assertEqual(observe(text.replace(old, old.replace(before, after)), row, 0, 0), {"state": "unreadable"})
        for old, new in (("1. Yes, grant", "1. Yes, and grant"), ("4. No, deny", "4. No, and deny"), ("in this conversation", "here"),
                         ("settings.json", "disk"), ("and always deny", "and always grant")):
            with self.subTest(new=new):
                self.assertEqual(observe(text.replace(old, new), row, 0, 0), {"state": "unreadable"})

    def test_command_with_needs_you_shows_only_the_question(self):
        expected = {"state": "waiting", "dialog": "Run this command?", "model": "Example Model", "effort": "high"}
        wrapped = COMMAND.replace("echo sample", "echo sample\n  more sample\n  last part")
        moved = wrapped.replace("> 1.", "  1.").replace("  4.", "> 4.").replace("1 needs", "2 needs")
        inline = COMMAND.replace(":\n  echo", ": echo").replace("\n\n", "\n")
        full = COMMAND.replace("  echo sample", "x" * len(RULE) + "\ncontinued")
        always = COMMAND.replace("allow for this session", "and always allow 'sample' for this conversation")
        always = always.replace("Change the command", "Yes, and always allow 'sample' (save to settings)")
        for text in (COMMAND, wrapped, moved, inline, full, always, PANEL):
            with self.subTest(text=text):
                y = text.count("\n")
                self.assertEqual(observe(text, y, 99, 0), expected)
                self.assertEqual(observe(text, 4, 0, 0), expected)
                capture = Capture((), y, 99, len(RULE), text)
                with self.assertRaises(ValueError):
                    capture.idle()
                self.assertIsNone(capture.input_text(capture))

    def test_command_with_needs_you_wraps_a_word_at_column_zero(self):
        argument = "tests/test_more_arguments_and_options.py"
        command = "   check " + "x" * 148
        self.assertEqual(len(command), 157)
        panel = PANEL.replace(RULE, "─" * 190).replace("esc to cancel", "esc to cancel" + " " * 90)
        panel = panel.replace("  echo sample", command + "\n" + argument)
        panel = panel.replace("allow for this session", "and always allow in this conversation for commands that start with 'check'")
        panel = panel.replace("Change the command", "Yes, and always allow for commands that start with 'check' (Persist to settings.json)")
        y = panel.count("\n")
        self.assertEqual(len(panel.splitlines()[-1]), 190)
        expected = {"state": "waiting", "dialog": "Run this command?", "model": "Example Model", "effort": "high"}
        for word in (argument, "x" * 33, "界" * 17):
            text = panel.replace(argument, word) + "\n" * 11
            self.assertEqual(observe(text, y, 0, 0), expected)
            with self.assertRaises(ValueError):
                Capture((), y, 0, 190, text).idle()
        for word in ("x" * 32, "界" * 16, "x" * 191, "other " + argument, "\n" + argument, "> " + argument):
            text = panel.replace(argument, word)
            self.assertEqual(observe(text, text.count("\n"), 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(panel, 0, 0, 0), {"state": "unreadable"})

    def test_command_with_needs_you_rejects_incomplete_or_interrupted_menus(self):
        for old, new in (("Command", "Tool"), ("Requesting permission", "Earlier permission"), ("echo sample", ""),
                         (":\n  echo sample", ": > draft"), ("echo sample", "echo sample\n  Interrupted"),
                         ("echo sample", "echo sample\n  Press Enter to confirm or Esc to cancel"),
                         ("echo sample", "echo sample\n  ? for shortcuts    Example Model · high"),
                         ("echo sample", "echo sample\n  esc to cancel    Example Model · high"),
                         ("echo sample", "echo sample\nother"), ("high", "high · medium"),
                         ("Run this", "  more\nRun this"), ("agents", "agents · high"),
                         ("Yes, allow for this session", "Yes, grant permission"),
                         ("Run this command?", "Grant requested permission?"), ("Run this", "more\nRun this"),
                         ("echo sample", "echo sample\n> draft"), ("echo sample", "echo sample\n  esc to interrupt"),
                         ("echo sample", "echo sample\n  " + RULE[2:]), ("echo sample", "echo sample\n  1. Other"),
                         ("> 1.", "  1."), ("  2.", "> 2."), ("1. Yes", "1. No"), ("2.", "3."),
                         ("  2. Yes, allow for this session\n", ""), ("3. Change the command", "3. Other"),
                         ("4. No", "4. Yes"), ("4. No", "more\n4. No"), ("↑/↓", "Enter"),
                         ("tab Amend", "tab Other"), ("ctrl+g", "ctrl+x"), ("expand command", "expand command\nEnter"),
                         ("esc to cancel", "esc to interrupt"), ("auto · ", ""), ("high", "invalid"),
                         ("⚑", "●"), ("1 needs", "0 needs"), ("alt+[", "alt+]"), ("agents", "agents extra")):
            with self.subTest(old=old, new=new):
                self.assertIn(old, PANEL)
                text = PANEL.replace(old, new)
                self.assertEqual(observe(text, text.count("\n"), 0, 0), {"state": "unreadable"})
        missing = COMMAND.replace("  2. Yes, allow for this session\n", "").replace("Change the command", "Yes, allow once")
        self.assertEqual(observe(missing, 4, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(COMMAND, 4, 0, 1), {"state": "unreadable"})
        self.assertEqual(observe("earlier\n" + COMMAND, 0, 0, 0), {"state": "unreadable"})
        self.assertEqual(observe(COMMAND + "\nmore", 4, 0, 0), {"state": "unreadable"})
        text, y = screen(before=COMMAND.splitlines())
        self.assertEqual(observe(text, y, 2, 0)["state"], "idle")

    def test_auto_cancel_permission_still_needs_a_decision(self):
        menu = permission(footer=ACTIVE)
        self.assertEqual(observe("\n".join(menu), 4, 0, 0),
                         {"state": "waiting", "model": "Example Model", "effort": "high"})
        self.assertEqual(observe("\n".join(menu[1:]), 4, 0, 0), {"state": "unreadable"})

    def test_command_permission_retains_the_footer_model_even_at_column_zero(self):
        rows = ["Earlier Model · low", "Older transcript", *permission()]
        expected = {"state": "waiting", "model": "Example Model", "effort": "medium"}
        for y in (6, len(rows) - 1):
            with self.subTest(y=y):
                self.assertEqual(observe("\n".join(rows) + "\n   \n", y, 0, 0), expected)
        rows = permission(selected=4, footer="Esc to cancel         Example  Model (Preview) · Lab · high")
        rows[0:2] = ["Requesting permission for: echo sample"]
        self.assertEqual(observe("\r\n".join(rows), len(rows) - 1, 0, 0),
                         {"state": "waiting", "model": "Example  Model (Preview) · Lab", "effort": "high"})

    def test_command_permission_accepts_amend_and_expand_hint_without_enter(self):
        rows = permission()
        rows[-3] = "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command"
        self.assertEqual(observe("\n".join(rows), len(rows) - 1, 0, 0),
                         {"state": "waiting", "model": "Example Model", "effort": "medium"})

    def test_command_permission_requires_a_live_complete_menu_and_valid_footer(self):
        menu = permission()
        cases = (
            (menu[1:], 4, 0),
            (menu[:1] + menu[2:], 4, 0),
            (menu[:3] + ["Older selection"] + menu[4:], 4, 0),
            (menu[:4] + ["  1. Yes, run command"] + menu[5:], 4, 0),
            (menu[:7] + menu[8:], 4, 0),
            (menu[:8] + menu[9:], 4, 0),
            (menu[:8] + ["Earlier Enter command"] + menu[9:], 4, 0),
            (menu[:-3] + ["↑/↓ Navigate · Older transcript", *menu[-2:]], 4, 0),
            (menu[:-3] + ["tab Amend · ctrl+g edit/expand command", *menu[-2:]], 4, 0),
            (menu[:-1] + ["> 3. Enter next", menu[-1]], 4, 0),
            (menu[:-1] + ["esc to cancel  Example Model · unknown"], 4, 0),
            (menu[:-1] + ["esc to cancel  Example Model"], 4, 0),
            (menu + ["Later response"], 4, 0),
            (["Earlier transcript", *menu], 0, 0),
            (menu, 4, 1),
        )
        for rows, y, mode in cases:
            with self.subTest(rows=rows, y=y, mode=mode):
                self.assertEqual(observe("\n".join(rows), y, 0, mode), {"state": "unreadable"})

    def test_nonempty_draft_retains_a_full_width_bare_footer(self):
        label = "Example Model · medium"
        footer = label.rjust(len(RULE))
        text, y = screen(prompt="> draft", footer=footer)
        self.assertEqual(observe(text, y, 2, 0), {"state": "waiting", "model": "Example Model", "effort": "medium"})
        label = "Sample 模型 · high"
        footer = label.rjust(len(RULE) - 2)
        text, y = screen(prompt="> draft\n  more", footer=footer)
        self.assertEqual(observe(text, y + 1, 5, 0), {"state": "waiting", "model": "Sample 模型", "effort": "high"})

    def test_bare_footer_needs_a_nonempty_draft_and_right_alignment(self):
        label = "Example Model · medium"
        full = label.rjust(len(RULE))
        cases = (("> ", full), (">    ", full), ("> draft", full[1:]), ("> draft", label),
                 ("> draft", "Example Model · unknown".rjust(len(RULE))),
                 ("> draft", "Example Model".rjust(len(RULE))))
        for prompt, footer in cases:
            with self.subTest(prompt=prompt, footer=footer.strip(), width=len(footer)):
                text, y = screen(prompt=prompt, footer=footer)
                self.assertEqual(observe(text, y, 2, 0), {"state": "unreadable"})
