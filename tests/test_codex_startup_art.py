"""Synthetic startup art must not hide history or weaken fresh-chat checks."""
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
import test_codex_queue as queue
from agents import codex_layout
from agents.codex_input import Frame, _PLACEHOLDER
from engine.team_observation import codex_empty, lead_agent

LENGTHS = (8, 20, 23, 27, 29, 30, 32, 32, 33, 30, 30, 28, 24, 20, 11)
ALT_LENGTHS = (5, 17, 22, 23, 28, 29, 31, 32, 32, 33, 30, 30, 29, 25, 22, 18, 8)
WIDTH = 190
TIPS = ["To get started, describe a task or try one of these commands:",
        "/init - example", "/status - example", "/permissions - example", "/model - example", "/review - example"]


def screen(width=WIDTH, lengths=LENGTHS):
    rows = [""] * 43
    rows[1], rows[2] = ">_ generic client", "~/sample"
    for i, length in enumerate(lengths):
        pattern = "".join(chr(0x2801 + (i * 37 + j * 17) % 254) for j in range(length))
        rows[14 + i] = " " * ((width - length) // 2) + pattern
    rows[36], rows[39] = "Local  ⌃x b cycle", _PLACEHOLDER
    rows[41] = "  gpt-0.1-sample · ~/sample · main · Context 100% left"
    rows[42] = "  ← for agents · ? for shortcuts"
    return rows


def fresh(rows):
    with patch("agents.codex_startup._BANNER", re.compile(r">_ generic client")):
        return Frame(tuple(rows), 39, 2, WIDTH, 43).fresh()


def ready_frame(thread, *, tips=False, art=True):
    rows = screen(lengths=ALT_LENGTHS)
    rows[1], rows[2], rows[36] = ">_ OpenAI Codex (v0.180.0)", "/sample", ""
    if tips:
        rows[4:10] = TIPS
    if not art:
        rows[14:31] = [""] * 17
    rows[38] = rows[40] = "─" * WIDTH
    rows[41] = f"  {queue.FOOTER} · {thread} · Ready"
    layout = queue.LAYOUT if art else queue.LAYOUT._replace(resume_thread=thread)
    return Frame(tuple(rows), 39, 2, WIDTH, 43, layout=layout, native_placeholder=True, process=[30, [1, 2]])


class StartupArt(unittest.TestCase):
    def test_native_fresh_clear_and_resume_headers_need_an_idle_verified_frame(self):
        from agents.codex import _identity
        for tips, art in ((True, True), (False, True), (False, False)):
            with self.subTest(tips=tips, art=art):
                frame = ready_frame(queue.OTHER, tips=tips, art=art)
                self.assertFalse(codex_empty("\n".join(frame.rows), WIDTH))
                self.assertTrue(_identity(frame, "idle", 0)["reset_blank"])
                self.assertFalse(_identity(frame, "idle", 1)["reset_blank"])
                self.assertNotIn("reset_blank", _identity(frame._replace(process=None), "idle", 0))
                for changes in ({31: "earlier reply"}, {38: ""}, {39: "› example draft"},
                                {42: "Press Enter to confirm or Esc to cancel"}):
                    rows = tuple(changes.get(i, row) for i, row in enumerate(frame.rows))
                    self.assertFalse(_identity(frame._replace(rows=rows), "idle", 0).get("reset_blank"))
                self.assertFalse(_identity(frame._replace(native_placeholder=False), "idle", 0)["reset_blank"])

    def test_verified_ruled_reset_with_art_and_no_local_mode(self):
        for lengths in (LENGTHS, ALT_LENGTHS):
            with self.subTest(lengths=lengths):
                self.check_reset(lengths)

    def check_reset(self, lengths):
        rows = screen(lengths=lengths)
        art = range(14, 14 + len(lengths))
        if lengths == ALT_LENGTHS:
            self.assertFalse(fresh(rows))
            self.assertFalse(codex_empty("\n".join(rows), WIDTH))
        rows[1], rows[2], rows[36] = ">_ OpenAI Codex (v0.180.0)", "/sample", ""
        rows[38] = rows[40] = "─" * WIDTH
        rows[41] = f"  {queue.FOOTER} · {queue.OTHER} · Ready"

        def shown(changes=None, layout=queue.LAYOUT, dim=True):
            copy = rows.copy()
            for i, row in (changes or {}).items():
                copy[i] = row
            frame = Frame(tuple(copy), 39, 2, WIDTH, len(copy), native_placeholder=dim)
            return codex_layout.verified_frame(frame, lambda: layout)

        self.assertEqual(shown({36: "Local  ⌃x b cycle"}).fresh(), lengths == LENGTHS)
        after = shown()
        self.assertTrue(after.fresh())
        self.assertTrue(after.cleared(queue.frame()))
        self.assertFalse(after.cleared(after))
        self.assertFalse(after.cleared(queue.frame(queue.FOOTER + " · Ready")))
        self.assertFalse(codex_empty("\n".join(rows), WIDTH))
        self.assertFalse(shown(dim=False).fresh())
        self.assertFalse(shown(layout=None).fresh())
        self.assertFalse(shown({41: rows[41].removesuffix(" · Ready")},
                               codex_layout.Layout(("model", "context", "thread"))).fresh())
        self.assertTrue(shown({2: "~/sample"}).fresh())
        for changes in ({1: ">_ OpenAI Codex (v0.1.0)"}, {1: ">_ OpenAI Codex (v0.180.0-sample)"},
                        {2: "sample"}, {20: ""}, {20: rows[20][:-1]},
                        {20: rows[20][:-1] + "x"}, {13: rows[14], 14: ""},
                        {i: " " * 5 + rows[i] for i in art},
                        {i: "" for i in art}, {31: "earlier reply"}, {38: "", 40: ""},
                        {38: rows[38][1:]}, {40: ""}, {42: "  ? for shortcuts"},
                        {41: rows[41].replace(f" · {queue.OTHER}", "")}, {41: rows[41].replace("Ready", "Working")}):
            with self.subTest(changes=changes):
                self.assertFalse(shown(changes).fresh())

    def test_centered_art_is_fresh_and_empty(self):
        rows = screen()
        self.assertTrue(fresh(rows))
        self.assertTrue(codex_empty("\n".join(rows), WIDTH))

    def test_interior_spaces_in_braille_rows_are_allowed(self):
        rows = screen()
        row = rows[20]
        rows[20] = row[:-5] + " " + row[-4:]
        self.assertTrue(fresh(rows))
        self.assertTrue(codex_empty("\n".join(rows), WIDTH))

    def test_art_requires_a_known_matching_pane_width(self):
        rows = screen()
        self.assertFalse(codex_empty("\n".join(rows)))
        self.assertFalse(codex_empty("\n".join(rows), WIDTH - 20))
        with patch("agents.codex_startup._BANNER", re.compile(r">_ generic client")):
            self.assertFalse(Frame(tuple(rows), 39, 2, WIDTH - 20, 43).fresh())

    def test_lead_observation_uses_the_pinned_pane_width(self):
        rows = screen()
        cfg = {"meta": {"lead": ["lead"], "lead_panes": {"lead": "%1"},
                        "lead_agents": {"lead": "codex"}}, "members": {}}
        def tmux(cfg, *words):
            if words[0] == "list-panes":
                return "10 20 %1 0\n"
            if words[0] == "display-message":
                return f"30 0 client {WIDTH}"
            return "\n".join(rows)
        def observe():
            return lead_agent(tmux, lambda *args: {}, lambda *args: {}, lambda *args: {"state": "idle"},
                              lambda pid: 100, cfg, "lead", "%1", None, ["10", "20"])
        self.assertFalse(observe()["nonempty"])
        rows[20] = rows[20][:-1] + "x"
        self.assertTrue(observe()["nonempty"])

    def test_art_is_optional(self):
        rows = screen()
        rows[14:29] = [""] * 15
        self.assertTrue(fresh(rows))
        self.assertTrue(codex_empty("\n".join(rows), WIDTH))

    def test_history_text_wrong_shape_and_misplaced_art_are_rejected(self):
        for fault in ("text", "tab", "row_count", "length", "off_center", "history", "late_history", "misplaced"):
            with self.subTest(fault=fault):
                rows = screen()
                if fault == "text":
                    rows[20] = rows[20][:-1] + "x"
                elif fault == "tab":
                    rows[20] = rows[20][:-1] + "\t"
                elif fault == "row_count":
                    rows[20] = ""
                elif fault == "length":
                    rows[20] += "⠁"
                elif fault == "off_center":
                    rows[14:29] = [" " * 10 + row.lstrip(" ") for row in rows[14:29]]
                elif fault == "history":
                    rows[31] = "earlier conversation"
                elif fault == "late_history":
                    rows[37] = "earlier conversation"
                else:
                    rows[4], rows[14] = rows[14], ""
                self.assertFalse(fresh(rows))
                self.assertFalse(codex_empty("\n".join(rows), WIDTH))

    def test_location_and_input_guards_remain_at_any_context(self):
        low = screen()
        low[41] = low[41].replace("100%", "37%")
        self.assertTrue(fresh(low))
        for change in ("location", "draft", "shortcuts", "agents_hint"):
            with self.subTest(change=change):
                rows = screen()
                if change == "location":
                    rows[2] = "~/different"
                elif change == "draft":
                    rows[39] = "› draft"
                elif change == "shortcuts":
                    rows[42] = ""
                else:
                    rows[42] = "  ? for shortcuts"
                self.assertFalse(fresh(rows))


if __name__ == "____main__":
    unittest.main()
