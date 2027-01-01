"""A hyperlink in an answer exists only in the styled capture. It must not hide the thread, and nothing else may pass with it."""
import unittest
from unittest.mock import patch

import test_eng     # first: it makes the modules of AEM importable
from agents import adapters, codex_layout, terminal_read
import test_codex_bars as bars
import test_remote_panes as panes

OPEN, CLOSE = "\x1b]8;;file:///sample/a%20b.py\x1b\\", "\x1b]8;;\x1b\\"
LINK = f"{OPEN}a b.py{CLOSE}"
INCOMPLETE = (f"{OPEN}a b.py", f"a b.py{CLOSE}", f"{CLOSE}a b.py{OPEN}", f"{LINK}{CLOSE}", f"{OPEN}a b.py\n{CLOSE}",
              "\x1b]8;;file:///sample\x1b", "\x1b]8;file:///sample\x1b\\a b.py" + CLOSE, "\x1b]8;;file:///sample\x07a b.py\x1b]8;;\x07",
              f"\x1b]8;;file:///s\x1b[1mx\x1b\\a b.py{CLOSE}")
OTHER = ("\x1b]0;title\x1b\\", "\x1b]52;c;eA==\x1b\\", "\x1b[2J", "\x1b[3;3H", "\x1bPq\x1b\\", "\x0eq\x0f")


class Links(unittest.TestCase):
    def test_only_complete_links_go_and_all_their_text_stays(self):
        both = OPEN + "one" + "\x1b]8;id=k;https://example.com/;x\x1b\\" + "two" + CLOSE        # the next one without a close between
        for styled, text in ((f"see {LINK} now", "see a b.py now"), (LINK + LINK, "a b.pya b.py"), (both, "onetwo"),
                             (f"\x1b[1m{OPEN}a\x1b[0mb{CLOSE}", "\x1b[1ma\x1b[0mb"), (f"{LINK}\n\n{LINK}", "a b.py\n\na b.py"), ("none", "none")):
            self.assertEqual(terminal_read.without_links(styled), text)
        for styled in INCOMPLETE:
            with self.subTest(styled=styled):
                self.assertEqual(terminal_read.without_links(styled), styled)
                self.assertEqual(terminal_read.without_links(f"{LINK}\n{styled}"), f"a b.py\n{styled}")
        for escape in OTHER:
            self.assertEqual(terminal_read.without_links(LINK + escape), "a b.py" + escape)


class Seen(bars.Observed):
    """The real frame reader. The styled capture differs from the plain one as each test says."""

    def look(self, styled, shown="a b.py", placeholder=True, footer=None):
        composer = bars.codex_input._PLACEHOLDER if placeholder else "›"
        rows, y = bars.ruled(composer, above=("• See the file now",), **({"footer": footer} if footer else {}))
        rows = [row.replace("the file", shown) for row in rows]
        real = terminal_read.capture

        def capture(tmux, cfg, pane, *, styled_=styled, **kw):
            text = real(tmux, cfg, pane, **kw)
            return text.replace(shown, styled_) if kw.get("styled") else text

        with patch.object(terminal_read, "capture", capture):
            return self.seen(rows, y)

    def test_a_link_in_the_answer_keeps_the_thread_and_the_idle_state(self):
        for placeholder in (True, False):
            seen = self.look(LINK, placeholder=placeholder)
            self.assertEqual((seen["state"], seen.get("session")), ("idle", bars.THREAD))

    def test_any_other_difference_still_hides_the_thread(self):
        for styled in (*INCOMPLETE, *(LINK + escape for escape in OTHER), f"{OPEN}a c.py{CLOSE}", f"{OPEN}{CLOSE}", LINK + "!"):
            with self.subTest(styled=styled):
                self.assertNotIn("session", self.look(styled))

    def test_a_link_proves_no_thread_by_itself(self):
        """A thread ID in a link target, or in an answer, is no footer."""
        target = LINK.replace("sample", bars.THREAD)
        without = (bars.FOOTER_ROW.replace(f" · {bars.THREAD}", ""),)
        self.assertNotIn("session", self.look(target, footer=without))
        self.assertNotIn("session", self.look(f"{OPEN}{bars.THREAD}{CLOSE}", shown=bars.THREAD, footer=without))

    def test_the_other_readers_of_both_captures_agree(self):
        row, dimmed = "› Ask Codex to do anything", "› \x1b[2mAsk Codex to do anything\x1b[22m"
        text = f"see a b.py\n{row}"
        for link, found in ((LINK, (1, 2)), (f"{OPEN}a b.py", None)):
            with patch.object(terminal_read, "capture", return_value=f"see {link}\n{dimmed}"):
                self.assertEqual(codex_layout.native_prompt(None, {}, "%1", text), found)
        history = ["› own words", "", "• See a b.py"]
        for link, found in ((LINK, {"user_prompt": True}), (f"{OPEN}a b.py", {})):
            styled = "\x1b[1;2m›\x1b[0m own words\n\n• See " + link
            with patch.object(terminal_read, "capture", return_value=styled):
                got = adapters._pane_activity(None, {"meta": {}}, "%1", "\n".join(history), history, None,
                                              lambda rows, i: rows[i][2:] if rows[i].startswith("› ") else None, {"1", "2"})
                self.assertEqual(got, found)


class Pane(panes.Panes):
    """A real terminal and the real sender, with a simulated Codex."""
    sessions = dict(cora=("codex", panes.THREAD))

    def answer(self, text, session=panes.THREAD):
        """The next screen after a task, drawn when the composer is cleared."""
        for name, frame in panes.frames("codex", session).items():
            (self.shown["cora"] / name).write_text(frame.replace("Previous answer", text))
        self.tmux.run("send-keys", "-t", self.items["cora"]["pane"], "C-u")

    def test_after_an_answer_with_a_link_the_session_is_seen_and_gets_its_command_once(self):
        driver = self.bind("cora")
        self.assertEqual(driver.look()["state"], "idle")
        self.answer(f"Done ✅ 漢字, see {LINK} and {LINK}")
        self.until(lambda: "Done" in self.screen(driver.pane))
        self.assertIn(OPEN, self.tmux.run("capture-pane", "-pe", "-t", driver.pane))
        self.assertEqual(driver.look()["state"], "idle")
        self.assertEqual(self.act(driver), (True, ""))
        [sent] = self.sent("cora")
        self.assertTrue(sent.endswith(str(driver.lines["next"])), sent)     # a label may stand before it

    def test_another_thread_below_a_link_is_refused(self):
        driver = self.bind("cora")
        self.answer(f"Done, see {LINK}", panes.OTHER)
        self.until(lambda: panes.OTHER in self.screen(driver.pane))
        self.no("bound session changed", driver.look)
        self.assertEqual(self.act(driver)[0], "session changed before delivery")
        self.assertEqual(self.sent("cora"), [])


for _case, _base in ((Seen, bars.Observed), (Pane, panes.Panes)):
    for _name in dir(_base):
        if _name.startswith("test_") and _name not in vars(_case):
            setattr(_case, _name, None)     # only its own tests run here
del _case, _base


if __name__ == "__main__":
    unittest.main()
