"""Paired U+2500 composer rules and 0.180.0 first-launch tips welcome."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import codex, codex_input, codex_layout
from agents.adapters import adapter
import test_codex_hook as hooks
import test_codex_identity as identity
import test_codex_queue as base


WIDTH = 80
RULE = "─" * WIDTH
THREAD = base.THREAD
FOOTER_ROW = f"  gpt-0.1-sample · Context 20% left · {THREAD} · Ready"
HINTS_ROW = "  ? for shortcuts"
TIPS_WELCOME = (
    ">_ OpenAI Codex (v0.180.0)",
    "  /sample/project",
    "",
    "  To get started, describe a task or try one of these commands:",
    "  /init - create an AGENTS.md",
    "  /status - show current status",
    "  /permissions - choose approval mode",
    "  /model - choose model and reasoning",
    "  /review - review working tree",
    "",
)


class CodexBarsAndTips(unittest.TestCase):
    def layout(self):
        return codex_layout.Layout(("model", "context", "thread", "state"))

    def make_frame(self, rows, y, x=2, *, declared=True, placeholder=True):
        frame = codex_input.Frame(tuple(rows), y, x, WIDTH, 24, native_placeholder=placeholder)
        return codex_layout.verified_frame(frame, self.layout) if declared else frame

    def test_paired_rules_work_for_observer_layout_echo_and_queue(self):
        rows = ("• Earlier reply", RULE, codex_input._PLACEHOLDER, RULE, FOOTER_ROW, HINTS_ROW)
        self.assertEqual(codex.observe("\n".join(rows), 2, 2, False, width=WIDTH)["state"], "idle")

        frame = self.make_frame(rows, 2)
        self.assertIsNotNone(frame.layout)
        footer = frame.idle()
        self.assertIsNotNone(footer)
        self.assertEqual((footer.thread_id, footer.ready), (THREAD, True))

        echoed = self.make_frame(("• Earlier reply", RULE, "› Run: sample", RULE, FOOTER_ROW, HINTS_ROW), 2, x=13)
        self.assertTrue(echoed.echo(frame, "Run: sample", 13))
        submitted = self.make_frame(("• Earlier reply", "› Run: sample", RULE, "›", RULE, FOOTER_ROW, HINTS_ROW), 3, x=2)
        self.assertTrue(submitted.submitted())

    def test_guards_against_drafts_partial_rules_and_missing_layout(self):
        # Wrapped draft between composer and bottom rule stays waiting, never idle.
        draft_rows = (RULE, "› first line", "  second line", RULE, FOOTER_ROW, HINTS_ROW)
        self.assertEqual(codex.observe("\n".join(draft_rows), 1, 2, False, width=WIDTH)["state"], "waiting")
        self.assertIsNone(self.make_frame(draft_rows, 1).idle())

        # Partial / nonmatching / unpaired rules are rejected.
        partial = "─" * (WIDTH - 1)
        for rows, y in (
            ((partial, "›", partial, FOOTER_ROW, HINTS_ROW), 1),
            ((RULE, "›", partial, FOOTER_ROW, HINTS_ROW), 1),
            (("›", RULE, FOOTER_ROW, HINTS_ROW), 0),
            ((RULE, "›", FOOTER_ROW, HINTS_ROW), 1),
        ):
            with self.subTest(rows=rows):
                self.assertNotEqual(codex.observe("\n".join(rows), y, 2, False, width=WIDTH)["state"], "idle")
                self.assertIsNone(self.make_frame(rows, y).idle())

        # Missing layout on a Ready footer is still refused.
        rows = (RULE, codex_input._PLACEHOLDER, RULE, FOOTER_ROW, HINTS_ROW)
        self.assertIsNone(self.make_frame(rows, 1, declared=False).idle())

    def test_first_run_0_180_tips_welcome_plain_and_with_paired_rules(self):
        for body, y in (
            ((*TIPS_WELCOME, codex_input._PLACEHOLDER, "", FOOTER_ROW, HINTS_ROW), len(TIPS_WELCOME)),
            ((*TIPS_WELCOME, RULE, codex_input._PLACEHOLDER, RULE, FOOTER_ROW, HINTS_ROW), len(TIPS_WELCOME) + 1),
        ):
            with self.subTest(y=y):
                self.assertTrue(codex.codex_empty("\n".join(body), WIDTH))
                frame = self.make_frame(body, y, placeholder=True)
                self.assertTrue(frame.fresh())
                # Without verified native placeholder, a Ready welcome is not fresh.
                self.assertFalse(self.make_frame(body, y, placeholder=False).fresh())

        # Missing blank space, missing hint command, or relative location is rejected.
        no_blank = (*TIPS_WELCOME[:-1], codex_input._PLACEHOLDER, FOOTER_ROW, HINTS_ROW)
        self.assertFalse(self.make_frame(no_blank, len(no_blank) - 3).fresh())
        bad_hint = (*TIPS_WELCOME[:8], "  /other - nope", "", codex_input._PLACEHOLDER, FOOTER_ROW, HINTS_ROW)
        self.assertFalse(self.make_frame(bad_hint, len(bad_hint) - 3).fresh())
        rel_loc = (TIPS_WELCOME[0], "  relative/dir", *TIPS_WELCOME[2:], codex_input._PLACEHOLDER, FOOTER_ROW, HINTS_ROW)
        self.assertFalse(self.make_frame(rel_loc, len(rel_loc) - 3).fresh())


WORKING = "• Working (2s • esc to interrupt)"
BUSY = (WORKING, "1 background terminal running", "• 2 background terminals running · /ps to view · /stop to close",
        "[00:10] 5m timer running", "side-chat · sample")
LEGACY = ("  gpt-0.1-sample · Context 20% left", HINTS_ROW)


def ruled(*composer, above=("• Earlier reply", ""), top=RULE, bottom=RULE, footer=(FOOTER_ROW,)):
    """The rows and the row of the prompt."""
    return (*above, top, *composer, bottom, *footer), len(above) + 1


class Busy(unittest.TestCase):
    """A rule must hide nothing that a blank separator shows."""

    def frame(self, rows, y, x=2, *, layout=True):
        frame = codex_input.Frame(tuple(rows), y, x, WIDTH, 24, native_placeholder=True)
        return codex_layout.verified_frame(frame, lambda: codex_layout.Layout(("model", "context", "thread", "state"))) if layout else frame

    def test_an_active_job_above_the_rule_is_never_idle(self):
        for footer in ((FOOTER_ROW,), LEGACY):
            for above, idle in (*(((status, *gap), False) for status in BUSY for gap in ((), ("",))),
                                ((WORKING, "  └ Tip: sample"), False), (("• Earlier reply",), True), (("• Earlier reply", ""), True)):
                for composer in ("›", codex_input._PLACEHOLDER):
                    with self.subTest(footer=footer, above=above, composer=composer):
                        frame = self.frame(*ruled(composer, above=above, footer=footer))
                        self.assertEqual(bool(frame.idle()), idle)
                        plain = self.frame(*ruled(composer, above=above, top="", bottom="", footer=footer))
                        self.assertEqual(frame.idle(), plain.idle())
                        self.assertEqual(frame.submitted(), plain.submitted())

    def test_only_the_exact_pair_changes_and_only_to_blanks(self):
        rows, y = ruled("› first", "  second", "", "  third")
        self.assertEqual(codex.separated(rows, y + 1, WIDTH), list(ruled("› first", "  second", "", "  third", top="", bottom="")[0]))
        short, wide = RULE[1:], RULE + "─"
        for name, (rows, y), width in (("short", ruled("›", top=short, bottom=short), WIDTH), ("wide", ruled("›", top=wide, bottom=wide), WIDTH),
                                       ("top short", ruled("›", top=short), WIDTH), ("bottom short", ruled("›", bottom=short), WIDTH),
                                       ("indented", ruled("›", top="  " + RULE[2:], bottom="  " + RULE[2:]), WIDTH),
                                       ("no top", ruled("›", top=""), WIDTH), ("no bottom", ruled("›", bottom=""), WIDTH),
                                       ("other char", ruled("›", top="━" * WIDTH, bottom="━" * WIDTH), WIDTH),
                                       ("no footer", ruled("›", footer=("",)), WIDTH), ("no prompt", ruled("text"), WIDTH),
                                       ("no width", ruled("›"), 0), ("unknown width", ruled("›"), None), ("other width", ruled("›"), WIDTH + 1)):
            with self.subTest(name):
                self.assertEqual(codex.separated(rows, y, width), list(rows))
        self.assertEqual(codex.separated(("›",), 5, WIDTH), ["›"])

    def test_the_echo_compares_the_real_rules(self):
        idle = self.frame(*ruled("›"))
        rows, y = ruled("› Run: sample")
        self.assertTrue(self.frame(rows, y, 13).echo(idle, "Run: sample", 13))
        rows, y = ruled("› Run: sample", top="", bottom="")
        self.assertFalse(self.frame(rows, y, 13).echo(idle, "Run: sample", 13))


class Observed(unittest.TestCase):
    """The adapter's own probe with the real frame reader. Only the process lookup and the tmux output are made up."""

    def seen(self, rows, y, x=2, *, width=WIDTH, dim=True):
        text = "\n".join(rows)
        words = codex_input._PLACEHOLDER.partition(" ")[2]
        styled = text.replace(words, "\x1b[2m" + words + "\x1b[22m") if dim else text

        def tmux(cfg, command, *args):
            if command == "display-message":
                return "10 /dev/ttys001" if args[-1] == "#{pane_pid} #{pane_tty}" else f"{y} {x} 0 0 {width} 5"
            return styled if "-e" in args else text

        layout = codex_layout.Layout(("model", "context", "thread", "state"))
        with patch.object(codex_input, "process_table", return_value={}), patch.object(codex_input, "foreground", return_value=(11, (11, 10))), \
                patch.object(codex_layout, "declared", return_value=layout):
            return codex.codex_state(tmux, {}, "%1", observe_frame=adapter("codex").probe.keywords["observe_frame"])

    def check(self, rows, y, state, x=2, **more):
        seen = self.seen(rows, y, x, **more)
        self.assertEqual((seen["state"], seen.get("session")), (state, THREAD), rows)
        return seen

    def test_thread_and_state_are_read_through_the_rules(self):
        for composer in ("›", codex_input._PLACEHOLDER):
            self.check(*ruled(composer), "idle")
            for status in BUSY[:1]:
                for gap in ((), ("",)):
                    self.check(*ruled(composer, above=(status, *gap)), "busy")
        self.check(*ruled("›", footer=(FOOTER_ROW.replace("Ready", "Working"),)), "busy")
        self.check(*ruled(codex_input._PLACEHOLDER), "waiting", dim=False)

    def test_a_status_that_only_the_frame_knows_is_not_idle(self):
        rows, y = ruled("›", above=(BUSY[1],))
        plain, at = ruled("›", above=(BUSY[1],), top="", bottom="")
        self.assertEqual(self.seen(rows, y), self.seen(plain, at))

    def test_drafts_wait_also_when_wrapped(self):
        for lines, row, x in ((("› one",), 0, 5), (("› one",), 0, 2), (("› one", "  two"), 1, 5), (("› one", "", "  two"), 2, 5),
                              (("›", "", ""), 0, 2), (("! ls",), 0, 4)):
            for above in (("• Earlier reply", ""), (WORKING,)):
                with self.subTest(lines=lines, above=above):
                    rows, y = ruled(*lines, above=above)
                    seen = self.check(rows, y + row, "waiting", x)
                    self.assertEqual(seen["draft"], "text")
        lines = ("›", "  two")          # with the cursor above the last line the footer gives no thread, with or without rules
        rows, y = ruled(*lines)
        self.assertEqual(self.seen(rows, y)["state"], "waiting")
        self.assertEqual(self.seen(rows, y), self.seen(ruled(*lines, top="", bottom="")[0], y))

    def test_partial_rules_never_read_as_idle(self):
        for more in (dict(top=RULE[1:]), dict(bottom=RULE[1:]), dict(top=RULE[1:], bottom=RULE[1:]), dict(top="")):
            with self.subTest(more=more):
                self.assertNotEqual(self.seen(*ruled("›", **more)).get("state"), "idle")
        self.assertNotEqual(self.seen(*ruled("›"), width=WIDTH + 1).get("state"), "idle")


class Hook(hooks.Project):
    def test_an_unanswered_prompt_above_the_rule_blocks_a_saved_stop(self):
        self.signal("Stop")
        rule = "─" * 120
        for above, expected in (("› newer words", None), ("• Earlier reply", "idle")):
            for gap in ((), ("",)):
                rows = (above, *gap, rule, "›", rule, *LEGACY)
                with self.subTest(above=above, gap=gap):
                    self.assertEqual(self.observe("\n".join(rows), y=2 + len(gap)).get("hook_state"), expected)


class Pane(identity.PlainCodex):
    """The whole way on a private tmux server, from the screen to the queue."""

    def draw(self, *composer, above=("• gpt-0.1 reply", ""), at=(1, 3)):
        rule = "─" * 240
        rows = (*above, rule, *composer, rule, "  " + identity.ready())
        Path(self.dir, "now").write_text("\x1b[2J\x1b[H" + "\r\n".join(rows) + f"\x1b[{len(above) + 1 + at[0]};{at[1]}H")

    def begin(self, *composer, **more):
        self.write = lambda *args, **options: self.draw(*composer, **more)
        self.start(None)
        # Draw again at the final width. A resize would leave the cursor where the wrapped rules had put it.
        self.tmux("respawn-pane", "-k", "-t", self.target, "-e", "HOME=" + self.dir, "-e", "ENG_MEMBER=ben", self.binary)
        self.until(lambda: "Ready" in self.tmux("capture-pane", "-p", "-t", self.target))

    def test_ruled_composer_queues_only_when_idle(self):
        dim = "› \x1b[2m" + identity.PLACEHOLDER + "\x1b[22m"
        for composer, more, state in (((dim,), {}, "idle"), ((dim,), dict(above=("• gpt-0.1 reply", WORKING)), "busy"),
                                      (("› one", "  two"), dict(at=(2, 6)), "waiting")):
            with self.subTest(state=state):
                self.begin(*composer, **more)
                seen = self.seen()
                self.assertEqual((seen["state"], seen["session"]), (state, identity.A))
                line = f"Run: {identity.eng.command('next', 'ben')}"
                result = identity.subprocess.run(identity.eng.team()["members"]["ben"]["send"], input=line, capture_output=True, text=True, timeout=20)
                self.assertEqual((result.returncode, len(self.queued())), (0, 1) if state == "idle" else (2, 1), result.stdout)
                self.assertEqual(self.queued("typed"), [])
                self.tmux("kill-pane", "-t", self.target)


class QueueWithBars(base.QueueDelivery):
    def test_queue_delivers_through_paired_rules(self):
        rows = ("• Earlier reply", RULE, codex_input._PLACEHOLDER, RULE, FOOTER_ROW, HINTS_ROW)
        frame = codex_layout.verified_frame(
            codex_input.Frame(rows, 2, 2, WIDTH, 24, native_placeholder=True),
            lambda: codex_layout.Layout(("model", "context", "thread", "state")),
        )
        self.delivery.capture.return_value = frame
        self.delivery.run.side_effect = [base.HELP, f"Queued message {base.QUEUED} for thread {THREAD}.\n"]
        code, output, line = self.invoke(base.ActionKind.NEXT)
        self.assertEqual((code, output), (0, "queued"))
        self.delivery.run.assert_called_with(self.binary, "queue", "--thread", THREAD, "--message", str(line))
        self.delivery.send.assert_not_called()


for _case, _parent in ((QueueWithBars, base.QueueDelivery), (Hook, hooks.Project), (Pane, identity.PlainCodex)):     # only the setup is shared
    for _name in dir(_parent):
        if _name.startswith("test_") and _name not in vars(_case):
            setattr(_case, _name, None)
del _case, _parent


if __name__ == "__main__":
    unittest.main()
