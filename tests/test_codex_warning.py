"""A passive warning count beside the shortcuts must not hide an idle or new chat, and nothing else may pass with it."""
import unittest
from unittest.mock import Mock

import test_codex_identity as base
import test_codex_startup_art as art
from agents import codex, codex_layout
from agents.codex_input import Frame, Refused, wait_for_echo
from domain.values import FixedLine
from views.cells import cells

A, B = base.A, base.B
PROMPT = "› " + base.PLACEHOLDER
SHORT, AGENTS = "  ? for shortcuts", "  ← for agents · ? for shortcuts"
WARNING = "⚠ 1 warning · f2 to view"
LEGACY = "  gpt-0.1-sample · ~/sample · main · Context 37% left"
LAYOUTS = ((None, LEGACY), (base.READY, "  " + base.ready()), (base.REGULAR, "  " + base.regular()))
MALFORMED = ("⚠ 0 warnings · f2 to view", "⚠ 1 warnings · f2 to view", "⚠ 2 warning · f2 to view",
             "⚠ 02 warnings · f2 to view", "⚠ warning · f2 to view", "⚠ 1 warning", "⚠ 1 warning · f3 to view",
             "⚠ 1 warning · f2 to view now", "⚠ 1 warning · F2 to view", "⚠ 1 warning  f2 to view",
             "1 warning · f2 to view", "⚠ 1 error · f2 to view", "f2 to view", WARNING + "   " + WARNING,
             "Side chat   " + WARNING, "esc to interrupt   " + WARNING)


def beside(row, warning=WARNING, width=190):
    return row + warning.rjust(width - len(row))


def frame(items, *below, history=("• Earlier reply",), prompt=PROMPT, x=2):
    layout = codex_layout._configured(base.config(items)) if items else None
    rows = (*history, "", prompt, "", *below)
    return Frame(rows, len(history) + 1, x, 190, 43, layout=layout, native_placeholder=bool(items))


class Warnings(unittest.TestCase):
    def test_the_exact_suffix_reads_like_the_plain_row(self):
        for items, status in LAYOUTS:
            for row in (SHORT, AGENTS):
                plain = frame(items, status, row)
                self.assertIsNotNone(plain.idle())
                for warning in (WARNING, "⚠ 2 warnings · f2 to view", "⚠ 10 warnings · f2 to view"):
                    with self.subTest(items=items, row=row, warning=warning):
                        seen = frame(items, status, beside(row, warning), "")
                        self.assertEqual(seen.idle(), plain.idle())
                        self.assertEqual(seen.footer().thread_id, A if items else None)

    def test_a_declared_layout_is_attached_with_the_suffix(self):
        for items, status in LAYOUTS[1:]:
            seen = frame(items, status, beside(AGENTS))
            self.assertEqual(codex_layout.verified_frame(seen._replace(layout=None), lambda: seen.layout), seen)

    def test_any_other_suffix_or_place_is_unknown(self):
        for items, status in LAYOUTS:
            rows = [(status, beside(AGENTS, bad)) for bad in MALFORMED]
            rows += [(status, AGENTS + gap + WARNING) for gap in ("", " ", " · ")]
            rows += [(status, WARNING.rjust(190)), (status, beside("  ← for agents")), (status, beside("  Side chat")),
                     (status, beside("  esc to interrupt")), (status, beside("  tab to queue message")),
                     (status, beside("  Side chat · ? for shortcuts")), (status, beside(AGENTS + " · x")),
                     (status, beside(AGENTS), "  Unknown panel"), (status, beside(AGENTS), AGENTS), (beside(status), AGENTS),
                     (beside(SHORT), status), (beside(status + " · ? for shortcuts"),)]
            for below in rows:
                with self.subTest(items=items, below=below):
                    self.assertEqual(codex.below_composer(below), list(below))
                    seen = frame(items, *below)
                    self.assertIsNone(seen.footer())
                    self.assertIsNone(seen.idle())
                    self.assertFalse(seen.fresh())

    def test_busy_draft_and_permission_stay_not_idle(self):
        for items, status in LAYOUTS:
            row = beside(AGENTS)
            for seen in (frame(items, status, row, prompt="› half", x=6), frame(items, status, row, prompt="› half"),
                         frame(items, status, row, x=3),
                         frame(items, status, row, history=("• Working (3s • esc to interrupt)",)),
                         frame(items, status, row, history=("• 1 background terminal running",)),
                         frame(items, status, row, "  Press enter to confirm or esc to cancel")):
                with self.subTest(items=items, seen=seen):
                    self.assertIsNone(seen.idle())
        for row in (SHORT, AGENTS):
            working = frame(base.READY, "  " + base.ready(state="Working"), beside(row))
            self.assertIsNone(working.idle())
            self.assertEqual(codex._identity(working, "idle"), {"state": "busy", "session": A})
        self.assertIsNone(frame(base.READY, "  " + base.ready(), beside(AGENTS))._replace(native_placeholder=False).idle())

    def test_startup_art_is_fresh_only_with_the_agents_hint_and_a_blank_history(self):
        rows = art.screen()
        rows[42] = beside(AGENTS)
        self.assertTrue(art.fresh(rows))
        self.assertEqual(codex.observe("\n".join(rows), 39, 2, False)["state"], "idle")
        for at, text in ((42, beside(SHORT)), (42, beside(AGENTS, MALFORMED[0])), (31, "earlier conversation"),
                         (2, "~/different"), (39, "› draft")):
            with self.subTest(at=at, text=text):
                changed = list(rows)
                changed[at] = text
                self.assertFalse(art.fresh(changed))

    def test_a_reset_still_needs_a_blank_view_and_another_thread(self):
        row = beside(AGENTS)
        for items, footer in ((base.READY, base.ready), (base.REGULAR, base.regular)):
            before = frame(items, "  " + footer(A), row)
            with self.subTest(items=items):
                self.assertTrue(frame(items, "  " + footer(B), row, history=base.BLANK).cleared(before))
                self.assertFalse(frame(items, "  " + footer(A), row, history=base.BLANK).cleared(before))
                self.assertFalse(frame(items, "  " + footer(B), row).cleared(before))

    def test_the_echo_keeps_its_exact_menu_and_footer(self):
        menu = ("• Earlier reply", "", "› /clear  clear the terminal and start a new chat")
        for items, status in LAYOUTS:
            idle = frame(items, status, beside(AGENTS))
            for below in ((status,), (status, beside(AGENTS))):
                with self.subTest(items=items, below=below):
                    echo = frame(items, *below, history=menu, prompt="› /clear", x=8)
                    self.assertTrue(echo.echo(idle, "/clear", 8))
                    wrong = tuple(row.replace("› /clear  ", "› /clear-extra  ") for row in echo.rows)
                    self.assertFalse(echo._replace(rows=wrong).echo(idle, "/clear", 8))
                    other = tuple(row.replace("37%", "38%") for row in echo.rows)
                    self.assertFalse(echo._replace(rows=other).echo(idle, "/clear", 8))
            bad = frame(items, status, beside(AGENTS, MALFORMED[0]), history=menu, prompt="› /clear", x=8)
            self.assertEqual(bad.echo(idle, "/clear", 8), False)

    def startup_echo(self, warning=WARNING):
        rows = art.screen()
        rows[1] = base.BLANK[0]
        rows[-1] = beside(AGENTS, warning)
        idle = Frame(tuple(rows), 39, 2, art.WIDTH, len(rows))
        self.assertTrue(idle.fresh())
        line = FixedLine("next", "worker", program="/example/eng.py", folder="/example").labelled("example")
        rows[idle.y] = "› " + line
        rows[-1] = beside("", warning)
        return line, idle, idle._replace(rows=tuple(rows), x=2 + len(line))

    def test_startup_echo_accepts_only_the_same_warning_and_exact_frame(self):
        for warning, changed_count in ((WARNING, "⚠ 2 warnings · f2 to view"),
                                       ("⚠ 10 warnings · f2 to view", "⚠ 11 warnings · f2 to view")):
            line, idle, echoed = self.startup_echo(warning)
            with self.subTest(warning=warning):
                self.assertTrue(echoed.echo(idle, line, echoed.x))
                changed = echoed._replace(rows=(*echoed.rows[:-1], beside("", changed_count)))
                self.assertFalse(changed.echo(idle, line, echoed.x))
        line, idle, echoed = self.startup_echo()
        for status in (echoed.rows[-1][1:], " " + echoed.rows[-1], echoed.rows[-1] + " more",
                       beside("  ← for agents"), WARNING, beside("", MALFORMED[0])):
            with self.subTest(status=status):
                bad = echoed._replace(rows=(*echoed.rows[:-1], status))
                self.assertFalse(bad.echo(idle, line, echoed.x))
        for y, text in ((16, "⠁"), (37, "Press enter to confirm or esc to cancel"), (40, "  more"),
                        (41, echoed.rows[41].replace("100%", "99%")), (41, echoed.rows[41] + " "),
                        (39, echoed.rows[39] + " more"), (38, "• New reply")):
            with self.subTest(row=y, text=text):
                bad = echoed._replace(rows=(*echoed.rows[:y], text, *echoed.rows[y + 1:]))
                self.assertFalse(bad.echo(idle, line, echoed.x))
        for bad in (echoed._replace(width=191), echoed._replace(height=44),
                    echoed._replace(layout=codex_layout._configured(base.config(base.READY))),
                    echoed._replace(rows=(*echoed.rows[:-1], "", echoed.rows[-1]))):
            self.assertFalse(bad.echo(idle, line, echoed.x))
        for row in (AGENTS, SHORT, beside(SHORT), echoed.rows[-1]):
            with self.subTest(previous=row):
                before = idle._replace(rows=(*idle.rows[:-1], row))
                self.assertFalse(echoed.echo(before, line, echoed.x))
        before, after = (f._replace(rows=(*f.rows[:38], "• Earlier reply", *f.rows[39:])) for f in (idle, echoed))
        self.assertFalse(before.fresh())
        self.assertTrue(after.echo(before, line, echoed.x))
        before, after = (f._replace(rows=tuple(r.replace("~/sample", "~/sample ← for agents") for r in f.rows))
                         for f in (idle, echoed))
        before = before._replace(rows=(*before.rows[:-1], beside(SHORT)))
        self.assertFalse(after.echo(before, line, echoed.x))
        no_art = ("",) * 15
        self.assertTrue(echoed._replace(rows=(*echoed.rows[:14], *no_art, *echoed.rows[29:])).echo(
            idle._replace(rows=(*idle.rows[:14], *no_art, *idle.rows[29:])), line, echoed.x))
        solo = idle._replace(rows=(*idle.rows[:-1], echoed.rows[-1]))
        self.assertIsNone(solo.idle())
        self.assertFalse(solo.submitted())

    def test_prior_work_needs_the_same_verified_idle_frame_and_exact_echo(self):
        line = FixedLine("save", "worker", program="/example/eng.py", folder="/example")
        prompt = "› " + line
        idle = frame(None, LEGACY, beside(AGENTS), "", "")
        echo = frame(None, LEGACY, beside(""), "", "", prompt=prompt, x=len(prompt))
        self.assertIsNotNone(idle.idle())
        self.assertFalse(idle.fresh())
        self.assertTrue(echo.echo(idle, line, echo.x))
        self.assertFalse(echo.echo(idle, line, echo.x, exact_capture=False))
        for bad in (frame(None, LEGACY, beside(AGENTS), "", "", prompt="› edited"),
                    idle._replace(x=3), frame(None, LEGACY, beside(""), "", "")):
            self.assertIsNone(bad.idle())
            self.assertFalse(echo.echo(bad, line, echo.x))
        for history in (("• Working (3s • esc to interrupt)",), ("Press enter to confirm or esc to cancel",)):
            before = frame(None, LEGACY, beside(AGENTS), history=history)
            after = frame(None, LEGACY, beside(""), history=history, prompt=prompt, x=echo.x)
            self.assertIsNone(before.idle())
            self.assertFalse(after.echo(before, line, echo.x))
        for bad in (echo._replace(rows=("• Changed reply", *echo.rows[1:])),
                    echo._replace(rows=echo.rows[:-1]), echo._replace(y=echo.y + 1),
                    echo._replace(rows=(*echo.rows[:-3], "", echo.rows[-3], "")),
                    echo._replace(rows=(*echo.rows[:-1], "Press enter to confirm or esc to cancel"))):
            self.assertFalse(bad.echo(idle, line, echo.x))
        for items, status in LAYOUTS[1:]:
            before = frame(items, status, beside(AGENTS))
            after = frame(items, status, beside(""), prompt=prompt, x=echo.x)
            self.assertIsNotNone(before.idle())
            self.assertFalse(after.echo(before, line, echo.x))

    def test_declared_warning_echo_requires_the_same_ready_thread_and_exact_capture(self):
        warning = "⚠ 2 warnings · f2 to view"
        status = f"  {base.MODEL} · {A} · Ready"
        idle = frame(base.READY, status, beside(AGENTS, warning), "", history=base.BLANK)
        self.assertTrue(idle.fresh())
        line = FixedLine("next", "worker", program="/example/eng.py", folder="/example").labelled("example")

        def capture(command=line, footer=status, row=beside("", warning), layout=idle.layout):
            prompt = "› " + command
            raw = frame(None, footer, row, "", history=base.BLANK, prompt=prompt, x=len(prompt))
            return codex_layout.verified_frame(raw, lambda: layout)

        echo = capture()
        self.assertTrue(echo.echo(idle, line, echo.x))
        self.assertIsNone(echo.footer())
        self.assertFalse(echo.echo(idle, line, echo.x, exact_capture=False))
        for command in (FixedLine("clear", "worker"), str(line)):
            shown = capture(command)
            self.assertFalse(shown.echo(idle, command, shown.x))
        for bad in (capture(layout=None), capture(layout=codex_layout.Layout(("model", "thread", "state"))),
                    capture(footer=status.replace(A, B)), capture(footer=status.replace("Ready", "Working")),
                    capture(footer=status.replace("high", "low")), capture(row=beside("", WARNING)),
                    capture(row=" " + beside("", warning)), capture(line + "x"), echo._replace(x=echo.x - 1)):
            with self.subTest(bad=bad):
                self.assertFalse(bad.echo(idle, line, echo.x))
        self.assertFalse(echo.echo(idle._replace(native_placeholder=False), line, echo.x))
        for items, footer in ((base.READY, status.replace(f" · {A}", "")), (base.REGULAR, "  " + base.regular())):
            before = frame(items, footer, beside(AGENTS, warning), "", history=base.BLANK)
            after = capture(footer=footer, layout=before.layout)
            self.assertIsNotNone(before.idle())
            self.assertFalse(after.echo(before, line, echo.x))
        for command in ("/clear", "draft", line + "x!"):
            self.assertIsNone(capture(command).layout)

    def test_warning_echo_requires_a_fixed_ordinary_command_at_the_exact_cursor(self):
        line, idle, echoed = self.startup_echo()
        for command in (FixedLine("compact", "worker"), "ordinary example text"):
            composer = "› " + command
            rows = (*echoed.rows[:39], composer, *echoed.rows[40:])
            self.assertFalse(echoed._replace(rows=rows, x=len(composer)).echo(idle, command, len(composer)))
        partial = echoed._replace(rows=(*echoed.rows[:39], echoed.rows[39][:-1], *echoed.rows[40:]))
        for bad in (echoed._replace(x=idle.x), echoed._replace(x=echoed.x - 1), partial):
            with self.subTest(cursor=bad.x, prompt=bad.rows[bad.y]):
                self.assertFalse(bad.echo(idle, line, echoed.x))
                delivery = Mock(deadline=9)

                def capture(_target, selection_y=None):
                    if selection_y is not None:
                        row = bad.rows[selection_y]
                        return bad, row[:bad.x] + "\x1b[7m" + row[bad.x:] + "\x1b[0m"
                    return bad if delivery.capture.call_count == 1 else echoed

                delivery.capture.side_effect = capture
                with self.assertRaises(Refused):
                    wait_for_echo(delivery, "pane", idle, line, echoed.x, cells)
                delivery.capture.assert_called_once()
                delivery.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
