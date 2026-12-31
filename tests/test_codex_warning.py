"""A passive warning count beside the shortcuts must not hide an idle or new chat, and nothing else may pass with it."""
import unittest

import test_codex_identity as base
import test_codex_startup_art as art
from agents import codex, codex_layout
from agents.codex_input import Frame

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


if __name__ == "__main__":
    unittest.main()
