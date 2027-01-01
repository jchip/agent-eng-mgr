"""The CLI talks only to a private foreground fixture. No agent account is involved."""
import contextlib
from dataclasses import replace
import io
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import ROOT, eng
import test_agy as agy
import test_agy_question as question
import test_window
from agents.agy_delivery import Capture, cleared, settle
from domain.values import ActionKind, FixedLine
from store.state import SERVER_PIN, discard
import loop
import type_line
import window

SCRIPT = str(Path(ROOT, "eng", "type_line.py"))
RULE = "─" * 240
FOOTER = "? for shortcuts    Example Model · medium"
MENU = "> /clear  Clear conversation"
COMPACT = "> /compact  Summarize conversation"
CONFIRM = "Press Enter to confirm or Esc to cancel"
AUTO_TEXT = "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)"
LABEL = "auto · Example Model · high"
AUTO_FOOTER = "? for shortcuts    " + LABEL
IDLE = "? for shortcuts".ljust(len(RULE) - len(LABEL)) + LABEL
WELCOME = ("\n      ▄▀▀▄        Antigravity CLI 2.3.4\n"
           "     ▀▀▀▀▀▀       account (Sample Plan)\n"
           "    ▀▀▀▀▀▀▀▀      Example Model (High)\n"
           "   ▄▀▀    ▀▀▄     ~/project\n"
           "  ▄▀▀      ▀▀▄\n")
CLEAR = ("> /clear  Clear conversation and start a new one\n\n"
         "  ↑/↓ Navigate · enter Select · tab Complete\n"
         + "esc to cancel".ljust(len(RULE) - len(LABEL)) + LABEL)
LOWER = CLEAR.replace("Navigate", "navigate").replace("Select", "select").replace("Complete", "complete")
SURVEY = "How is the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"
CONTRACTED_SURVEY = "How's the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"
SURVEY_FOOTER = FOOTER + "\r\n" + SURVEY

# A real foreground process named agy that draws only the frames supplied by the test.
FIXTURE = r'''
#include <stdio.h>
#include <string.h>
#include <termios.h>

int main(int argc, char **v) {
    struct termios tty;
    tcgetattr(0, &tty);
    tty.c_lflag &= ~(ECHO | ICANON);
    tty.c_cc[VMIN] = 1;
    tcsetattr(0, TCSANOW, &tty);
    setvbuf(stdout, NULL, _IONBF, 0);
    char buf[1024] = "";
    const char *question = "\r\nHow is the CLI experience so far?";
    const char *contracted = "\r\nHow's the CLI experience so far?";
    int survey = strstr(v[2], question) || strstr(v[2], contracted);
    fputs(v[2], stdout);
    for (int c; (c = getchar()) != EOF;) {
        if (survey && c >= '0' && c <= '3') {
            FILE *f = fopen(v[1], "a");
            fprintf(f, "survey %c\n", c);
            fclose(f);
            survey = strstr(v[6], question) || strstr(v[6], contracted);
            fputs(v[6], stdout);
        } else if (c == '\r' || c == '\n') {
            FILE *f = fopen(v[1], "a");
            fprintf(f, "%s\n", buf);
            fclose(f);
            fputs(argc > 7 && !strcmp(buf, "/clear") ? v[7] : v[5], stdout);
            memset(buf, 0, sizeof(buf));
        } else if (strlen(buf) + 1 < sizeof(buf)) {
            buf[strlen(buf)] = c;
            printf("%s%s%s\033[3;%zuH", v[3], buf, v[4], strlen(buf) + 3);
        }
    }
}
'''


def screen(history="old conversation", prompt="", footer=FOOTER, divider=RULE):
    row = 3 + history.count("\n")
    return f"\033[2J\033[H{history}\r\n{RULE}\r\n> {prompt}\r\n{divider}\r\n{footer}\033[{row};{3 + len(prompt)}H"


def auto_screen(prompt=AUTO_TEXT, color=90, footer=AUTO_FOOTER, column=3):
    row = f"\033[94m>\033[0m \033[{color}m{prompt}\033[0m"
    return f"\033[2J\033[Hold conversation\r\n{RULE}\r\n{row}\r\n{RULE}\r\n{footer}\033[3;{column}H"


class Proof(unittest.TestCase):
    def frame(self, prompt="", footer=FOOTER, history="old conversation", divider=RULE):
        rows = "\n".join((history, RULE, "> " + prompt, divider, footer))
        return Capture(("12", "34", "%9", "56", "$0", "@1"), 2 + history.count("\n"), 2 + len(prompt), 240, rows)

    def test_pinned_capture_rejects_changed_or_unavailable_target(self):
        header = "12 34 %9 56 $0 @1 2 2 240 0 0 agy"
        for i, bad in enumerate(("13", "35", "%8", "-", "-", "-", "?", "?", "?", "1", "1", "sh")):
            fields = header.split()
            fields[i] = bad
            with self.subTest(index=i), self.assertRaises(ValueError):
                Capture.read(lambda *args: " ".join(fields) + "\n" + self.frame().screen, {}, "%9", ["12", "34"])

    def test_survey_requires_exact_trailing_text_and_allows_blank_screen_rows(self):
        active = self.frame(footer=FOOTER + "\n" + SURVEY + "\n \n")
        self.assertTrue(active.survey())
        self.assertEqual(active.idle(allow_survey=True)["state"], "idle")
        with self.assertRaises(ValueError):
            active.idle()
        near = self.frame(footer=FOOTER + "\n" + SURVEY + " ")
        self.assertFalse(near.survey())
        with self.assertRaises(ValueError):
            near.idle(allow_survey=True)

    def test_contracted_survey_cannot_pass_as_custom_status(self):
        near = self.frame(footer=FOOTER + "\n" + CONTRACTED_SURVEY + " ")
        with self.assertRaises(ValueError):
            near.idle(allow_survey=True, confirm_custom=lambda: True)

    def test_only_a_new_approval_counts(self):
        idle = self.frame(footer=IDLE)
        for footer in (CLEAR, LOWER, MENU, "", "Any other row", "  1. Yes", CLEAR.replace("Example", "Another")):
            with self.subTest(footer=footer):
                self.assertFalse(self.frame("/clear", footer).approval(idle))
        asks = (CONFIRM, "  Requesting permission for: sample", "Run this command?", " Grant requested permission? ")
        for ask in asks:
            with self.subTest(ask=ask):
                self.assertTrue(self.frame("/clear", IDLE + "\n" + ask).approval(idle))
                old = self.frame(footer=IDLE, history=ask + "\nreply")
                self.assertFalse(self.frame("/clear", LOWER, history=ask + "\nreply").approval(old))
                self.assertTrue(self.frame("/clear", IDLE + "\n" + ask, history=ask + "\nreply").approval(old))
        for screen_text in (agy.GRANT, agy.SPACED, agy.COMMAND, agy.PANEL, question.MENU):
            self.assertTrue(replace(idle, screen=screen_text, y=screen_text.count("\n")).approval(idle))

    def test_the_gate_names_the_whole_target_and_the_cursor_only_for_the_text(self):
        gate = dict(self.frame().gate())
        self.assertEqual(gate, {"pid": "12", "start_time": "34", "pane_id": "%9", "pane_pid": "56", "session_id": "$0",
                                "window_id": "@1", "cursor_y": "2", "cursor_x": "2", "pane_width": "240", "pane_in_mode": "0",
                                "pane_dead": "0", "pane_current_command": "agy"})
        self.assertEqual(gate.keys() - dict(self.frame().gate(cursor=False)).keys(), {"cursor_y", "cursor_x"})

    def test_a_draft_between_the_two_looks_gets_no_typing(self):
        idle = self.frame()
        for draft in (replace(self.frame("draft"), x=2), self.frame("draft"), replace(idle, width=239), replace(idle, y=3)):
            with self.subTest(draft=draft), patch.object(Capture, "read", side_effect=[idle, draft]), \
                    patch("type_line.server_pin", return_value=["12", "34"]), patch("window.server", return_value=["12", "34"]), \
                    patch("type_line.check_lead"), patch("window.tmux", side_effect=AssertionError("typed")):
                with self.assertRaises((ValueError, IndexError)):
                    type_line.deliver_agy(SimpleNamespace(lead=True, who="lead", prompt=">"), {}, {}, "%9", FixedLine(ActionKind.COMPACT, "lead"))

    def test_settling_waits_for_an_unchanged_screen_but_not_forever(self):
        for frames, reads in (("aa", 2), ("abcc", 4), ("abababababababababab", 12)):
            now, seen = [0.0], iter(frames)
            with self.subTest(frames=frames), patch("time.monotonic", lambda: now[0]), \
                    patch("time.sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)):
                settle(lambda: next(seen))
                self.assertEqual(len(frames) - len(list(seen)), reads)

    def test_welcome_requires_a_changed_history_and_the_same_target_and_model(self):
        old = self.frame(footer=IDLE)
        fresh = self.frame(history=WELCOME, footer=IDLE)
        self.assertTrue(fresh.fresh_chat(old))
        self.assertTrue(fresh.welcome())
        other = WELCOME.replace("2.3.4", "10.0.1").replace("account (Sample Plan)", "user (Plan)")
        other = other.replace("~/project", "/sample").replace("Example Model (High)", "Another Model (Low)")
        self.assertTrue(self.frame(history=other, footer=IDLE.replace(LABEL, " auto · Another Model · low")).welcome())
        self.assertFalse(fresh.fresh_chat(fresh))
        self.assertFalse(fresh.fresh_chat(self.frame(footer=IDLE.replace("Example", "Another"))))
        self.assertFalse(fresh.fresh_chat(self.frame(footer=IDLE.replace("high", "low"))))
        for changed in (replace(fresh, identity=("other",)), replace(fresh, width=239)):
            with self.assertRaises(ValueError):
                changed.fresh_chat(old)
        frames = iter((fresh, old))
        self.assertFalse(cleared(lambda: next(frames), old, lambda: None))

    def test_welcome_requires_only_the_exact_banner_and_empty_native_prompt(self):
        fresh = self.frame(history=WELCOME, footer=IDLE)
        rows = fresh.screen.split("\n")
        for i in range(len(rows)):
            with self.subTest(missing=i):
                self.assertFalse(replace(fresh, screen="\n".join(rows[:i] + rows[i + 1:])).welcome())
        for before, after in (("▄▀▀▄", "▀▀▀▀"), ("2.3.4", "version"), ("account (Sample Plan)", "account"),
                              ("Sample Plan", " "), ("~/project", "old conversation"), ("(High)", "(Low)"),
                              ("Example", "Another"), ("  ▄▀▀      ▀▀▄", "old conversation"),
                              ("auto · ", " " * 7), ("high", "low "), ("? for shortcuts ", "? for shortcuts"),
                              (RULE, RULE[:-1]), ("> ", "> draft"), ("2.3.4", "2.3.4 extra")):
            with self.subTest(before=before, after=after):
                self.assertFalse(replace(fresh, screen=fresh.screen.replace(before, after, 1)).welcome())
        for changed in (self.frame(history="old conversation" + WELCOME, footer=IDLE),
                        self.frame(history=WELCOME + "old conversation", footer=IDLE),
                        self.frame(history=WELCOME, footer=IDLE + "\n" + CONFIRM),
                        self.frame(history=WELCOME, footer=IDLE, divider=RULE[:-7] + " ctx 0%"),
                        self.frame(history=WELCOME, footer=IDLE.replace("auto · ", " " * 7).replace(" · high", "")),
                        replace(fresh, x=3), replace(fresh, y=7), replace(fresh, width=241)):
            self.assertFalse(changed.welcome())
            self.assertFalse(changed.fresh_chat(replace(self.frame(footer=IDLE), width=changed.width)))

    def test_fresh_requires_changed_empty_chat_and_stable_pane(self):
        idle, fresh = self.frame(), self.frame(history="New chat")
        self.assertTrue(fresh.fresh_chat(idle))
        self.assertFalse(fresh.fresh_chat(fresh))
        self.assertFalse(self.frame(history="New chat", divider=RULE[:-8] + " ctx 45%").fresh_chat(idle))
        self.assertFalse(self.frame(history="Chat cleared").fresh_chat(idle))
        for changed in (replace(fresh, identity=("other",)), self.frame("draft", history="New chat"),
                        self.frame(history="New chat", footer=FOOTER + "\n" + CONFIRM)):
            with self.assertRaises(ValueError):
                changed.fresh_chat(idle)
        frames = iter((fresh, idle))
        self.assertFalse(cleared(lambda: next(frames), idle, lambda: None))


class Appearing(unittest.TestCase):
    """Only agy's own hint may stand in the composer when the text is typed."""
    def idle(self, style, x=2):
        rows = ["old conversation", RULE, "> " + AUTO_TEXT, RULE, AUTO_FOOTER]
        styled = "\n".join([*rows[:2], f"\033[94m>\033[39m \033[{style}m{AUTO_TEXT}\033[0m", *rows[3:]])
        try:
            return bool(Capture(("12", "34", "%9", "56", "$0", "@1"), 2, x, 240, "\n".join(rows), styled).idle())
        except ValueError:
            return False

    def test_the_hint_is_idle_but_text_never_is(self):
        for style in (90, 2, "2;90", "38;5;244", "38;2;128;128;128"):
            with self.subTest(style=style):
                self.assertTrue(self.idle(style))
        for style in (0, 1, 37, 34, 7, "2;34", "2;7", "90;4", "90;41", "38;5;252", "38;5;12", "38;2;128;40;40", "38"):
            with self.subTest(style=style):
                self.assertFalse(self.idle(style))
        self.assertFalse(self.idle(90, x=3))


class Adapter(test_window.Windows):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise unittest.SkipTest("private foreground fixture needs cc")
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.binary = Path(tmp.name, "agy")
        subprocess.run([compiler, "-x", "c", "-", "-o", str(cls.binary)], input=FIXTURE,
                       text=True, check=True, capture_output=True, timeout=20)

    def launch(self, *, lead=False, first=None, echo=FOOTER, after=None, prefix="", env=(), after_skip=None,
               history="old conversation", after_clear=None):
        self.received = Path(self.dir, "received")
        self.tmux("set-option", "-t", "t", "default-size", "240x30")
        start = f"\033[2J\033[H{history}\r\n{RULE}\r\n> {prefix}"
        end = "\r\n" + RULE + "\r\n" + echo.replace("\n", "\r\n")
        self.target = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", *env, str(self.binary),
                                str(self.received), first or screen(history), start, end, after or screen(),
                                after_skip or screen(history), *([after_clear] if after_clear else []))
        self.tmux("resize-window", "-t", self.target, "-x", "240", "-y", "30")
        self.until(lambda: "Example Model" in self.capture())
        self.assertEqual(self.tmux("display-message", "-p", "-t", self.target, "#{pane_current_command}"), "agy")

        def setup(cfg):
            if lead:
                cfg["meta"]["lead_panes"] = {"lead": self.target}
            else:
                cfg["members"]["ben"].update(agent="agy", pane=self.target, send=["send"], answer_send=["answer"])
        self.settings(setup)
        with eng.data() as db:
            loop.value(db, "tmux", window.server(eng.team()))

    def capture(self):
        return self.tmux("capture-pane", "-p", "-t", self.target)

    def run_cli(self, line, *, lead=False, who=None, manage=None, prompt=">", change=None, before_enter=None,
                before_skip=None, after_skip=None):
        who = who or ("lead" if lead else "ben")
        cmd = [SCRIPT, "--dir", self.team, "--from", who, "--prompt", prompt] + (["--lead"] if lead else [])
        if manage is None and not (change or before_enter or before_skip or after_skip):
            result = subprocess.run([sys.executable, "-B", *cmd], input=line, capture_output=True, text=True, timeout=15)
            return result.returncode, result.stdout + result.stderr
        team, tmux, self.keys = eng.team, window.tmux, []

        def configured():
            cfg = team()
            if manage is not None:  # The configuration owner adds this field separately.
                cfg["members"]["ben"]["manage_context"] = manage
            return cfg

        def observe(cfg, *args):
            keys = args[-2].split("; display-message")[0].split(maxsplit=3)[-1] if args[0] == "if-shell" else ""
            if keys:
                self.keys.append((keys, time.monotonic()))
            if before_skip and keys == "0":
                before_skip()
            if before_enter and keys == "Enter":
                before_enter()
            result = tmux(cfg, *args)
            if change and keys.startswith("-l "):
                change()
            if after_skip and keys == "0" and (result or "").strip() == "sent":
                after_skip()
            return result

        with patch.object(eng, "team", configured), patch.object(window, "tmux", observe), \
             patch.object(sys, "stdin", io.StringIO(line)), patch.object(sys, "argv", cmd), \
             patch.object(sys, "path", sys.path.copy()), patch.dict(os.environ), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                runpy.run_path(SCRIPT, run_name="__main__")
            except SystemExit as exit:
                return exit.code, output.getvalue()
        return 0, output.getvalue()

    def delivered(self, line, **kwargs):
        code, out = self.run_cli(line + "\n", **kwargs)
        self.assertEqual(code, 0, out)
        self.until(self.received.exists)
        self.assertEqual(self.received.read_text().splitlines(), [line])

    def blocked(self, line, **kwargs):
        code, out = self.run_cli(line, **kwargs)
        self.assertNotEqual(code, 0, out)
        self.assertFalse(self.received.exists(), out)

    def notices(self, who="lead"):
        return FixedLine(ActionKind.WAKE_LEAD, who, program=os.path.abspath(eng.__file__), folder=eng.folder())

    def test_only_opted_in_member_can_save(self):
        self.launch()
        line = loop.line(loop.SAVE, "ben")
        for value in (None, False, 1, "true"):
            self.blocked(line, manage=value)
        self.blocked("/clear")
        self.blocked("/compact")
        self.blocked(self.notices(), manage=True)
        self.blocked(line, manage=True, prompt="x")
        self.blocked(" " + line, manage=True)
        self.assertNotIn("Run:", self.capture())
        self.delivered(line, manage=True)

    def test_lead_accepts_only_its_own_exact_notices_line(self):
        self.launch(lead=True)
        good = self.notices()
        for text in ("/clear", "yes", "1", self.notices("ben"), loop.line(loop.SAVE, "ben"),
                     good + " ", good + "\n\n", good + "\n/compact", good.replace("notices", "next")):
            self.blocked(text, lead=True)
        self.blocked(good, lead=True, who="ben")
        self.blocked(good, lead=True, prompt="x")
        self.assertNotIn("Run:", self.capture())
        self.delivered(good, lead=True)

    def test_auto_mode_sends_a_fixed_member_line(self):
        self.launch(first=auto_screen(), echo=AUTO_FOOTER)
        self.assertEqual(loop.agy_state(eng.team(), self.target),
                         {"state": "idle", "model": "Example Model", "effort": "high"})
        self.delivered(loop.line(loop.NEXT, "ben"))

    def test_auto_mode_sends_the_fixed_lead_notices_line(self):
        self.launch(lead=True, first=auto_screen(), echo=AUTO_FOOTER)
        self.delivered(self.notices(), lead=True)

    def test_auto_mode_near_matches_and_dialogs_never_receive_literal_input(self):
        for first in (auto_screen(color=0), auto_screen(color=37), auto_screen(color="2;7"), auto_screen(prompt=AUTO_TEXT + " draft"),
                      auto_screen(column=4), auto_screen(footer=AUTO_FOOTER + "\r\n" + CONFIRM),
                      auto_screen().replace("old conversation", CONFIRM),
                      auto_screen(footer=AUTO_FOOTER.replace("auto ·", "other ·"))):
            with self.subTest(first=first):
                self.launch(first=first, echo=AUTO_FOOTER)
                self.blocked(loop.line(loop.NEXT, "ben"))
                self.assertNotIn("Run: python3", self.capture())

    def test_a_dim_or_grey_hint_takes_the_fixed_member_line(self):
        link = "\033]8;;https://example.com\033\\page\033]8;;\033\\ \033[4:3mold\033[0m conversation"
        for name, first, echo in (
                ("dim", auto_screen(color=2), AUTO_FOOTER), ("256 grey", auto_screen(color="38;5;244"), AUTO_FOOTER),
                ("padded", auto_screen(prompt=AUTO_TEXT + " " * 9), AUTO_FOOTER),
                ("history", auto_screen().replace("old conversation", link), AUTO_FOOTER),
                ("no auto prefix", auto_screen(footer=FOOTER), FOOTER)):
            with self.subTest(name):
                self.launch(first=first, echo=echo, history=link if name == "history" else "old conversation")
                self.assertEqual(loop.agy_state(eng.team(), self.target)["state"], "idle")
                self.received.unlink(missing_ok=True)
                self.delivered(loop.line(loop.NEXT, "ben"))

    def test_exact_active_survey_gets_one_skip_then_fixed_command(self):
        for lead in (False, True):
            with self.subTest(lead=lead):
                self.launch(lead=lead, first=screen(footer=SURVEY_FOOTER))
                self.received.unlink(missing_ok=True)
                fixed = self.notices() if lead else loop.line(loop.NEXT, "ben")
                code, output = self.run_cli(fixed, lead=lead)
                self.assertEqual(code, 0, output)
                self.until(self.received.exists)
                self.assertEqual(self.received.read_text().splitlines(), ["survey 0", fixed])

    def test_contracted_survey_gets_one_skip_then_fixed_member_command(self):
        self.launch(first=screen(footer=FOOTER + "\r\n" + CONTRACTED_SURVEY))
        fixed = loop.line(loop.NEXT, "ben")
        code, output = self.run_cli(fixed)
        self.assertEqual(code, 0, output)
        self.until(self.received.exists)
        self.assertEqual(self.received.read_text().splitlines(), ["survey 0", fixed])

    def test_contracted_survey_next_to_approval_gets_no_input(self):
        self.launch(first=screen(footer=FOOTER + "\r\n" + CONTRACTED_SURVEY + "\r\n" + CONFIRM))
        self.blocked(loop.line(loop.NEXT, "ben"))

    def test_survey_like_frames_never_receive_skip_or_literal_input(self):
        cases = (
            screen(footer=SURVEY_FOOTER.replace("[0] Skip", "[0] Later")),
            screen(footer=SURVEY_FOOTER.lower().replace("example model", "Example Model")),
            screen(footer=SURVEY_FOOTER + "\r\n" + CONFIRM),
            screen(history=CONFIRM, footer=SURVEY_FOOTER),
            screen(history="esc to interrupt", footer=SURVEY_FOOTER),
            screen(footer=SURVEY_FOOTER.replace("? for shortcuts", "esc to interrupt")),
            screen(history=SURVEY, prompt="draft", footer=SURVEY_FOOTER).replace("\033[3;8H", "\033[3;3H"),
            screen(footer=SURVEY_FOOTER).replace("\033[3;3H", "\033[3;4H"),
        )
        for frame in cases:
            with self.subTest(frame=frame):
                self.launch(lead=True, first=frame)
                self.blocked(self.notices(), lead=True)
                self.assertNotIn("Run:", self.capture())

    def test_survey_in_history_receives_only_the_fixed_command(self):
        for survey in (SURVEY, CONTRACTED_SURVEY):
            with self.subTest(survey=survey):
                self.launch(lead=True, history=survey)
                self.received.unlink(missing_ok=True)
                self.delivered(self.notices(), lead=True)

    def test_unpinned_survey_and_unlisted_key_receive_no_input(self):
        self.launch(lead=True, first=screen(footer=SURVEY_FOOTER))
        for key in ("0", "1", "2", "3", "yes"):
            self.blocked(key, lead=True)
        with eng.data() as db:
            loop.value(db, "tmux", ["0", "0"])
        self.blocked(self.notices(), lead=True)
        self.assertNotIn("Run:", self.capture())

    def test_survey_requires_fresh_empty_input_and_never_retries_skip(self):
        for frame in (screen(footer=SURVEY_FOOTER), screen(prompt="draft"), screen(footer=FOOTER + "\r\n" + CONFIRM)):
            with self.subTest(frame=frame):
                self.launch(lead=True, first=screen(footer=SURVEY_FOOTER), after_skip=frame)
                self.received.unlink(missing_ok=True)
                code, output = self.run_cli(self.notices(), lead=True)
                self.assertNotEqual(code, 0, output)
                self.assertEqual(self.received.read_text().splitlines(), ["survey 0"])
                self.assertNotIn("Run:", self.capture())

    def test_survey_checks_pin_again_before_the_fixed_line(self):
        self.launch(lead=True, first=screen(footer=SURVEY_FOOTER))

        def repin():
            with eng.data() as db:
                loop.value(db, "tmux", ["0", "0"])

        code, output = self.run_cli(self.notices(), lead=True, after_skip=repin)
        self.assertNotEqual(code, 0, output)
        self.assertEqual(self.received.read_text().splitlines(), ["survey 0"])
        self.assertNotIn("Run:", self.capture())

    def test_survey_skip_is_gated_at_send_on_the_same_foreground_pane(self):
        self.launch(lead=True, first=screen(footer=SURVEY_FOOTER))
        sent = []

        def copy_mode():
            self.tmux("copy-mode", "-t", self.target)

        self.blocked(self.notices(), lead=True, before_skip=copy_mode, after_skip=lambda: sent.append(True))
        self.assertEqual(sent, [])
        self.assertEqual(self.tmux("display-message", "-p", "-t", self.target, "#{pane_in_mode}"), "1")
        self.assertIn(SURVEY, self.capture())

    def test_only_managed_member_gets_exact_compact_once(self):
        self.launch(echo=COMPACT)
        for value in (None, False, 1, "true"):
            self.blocked("/compact", manage=value)
        for bad in (" /compact", "/compact ", "/compact extra", "/compact\n/clear", "/compact\n\n"):
            self.blocked(bad, manage=True)
        self.blocked("/compact", manage=True, who="other")
        self.assertNotIn("/compact", self.capture())
        self.settings(lambda cfg: cfg["members"]["ben"].update(manage_context=True))
        self.delivered("/compact")

    def test_member_compact_rechecks_composer_and_pin(self):
        for first in (screen(prompt="draft"), screen(footer="esc to interrupt    Example Model · medium"),
                      screen(footer=FOOTER + "\r\n" + CONFIRM)):
            with self.subTest(first=first):
                self.launch(first=first)
                self.blocked("/compact", manage=True)
                self.assertEqual(self.keys, [])
        self.launch(echo=COMPACT + "\n" + CONFIRM)
        self.blocked("/compact", manage=True)
        self.assertEqual([key for key, _ in self.keys], ["-l -- '/compact'"])
        self.launch(echo=COMPACT)
        with eng.data() as db:
            discard(db, SERVER_PIN)
        self.blocked("/compact", manage=True)
        self.assertEqual(self.keys, [])

    def test_revoked_management_stops_member_compact_before_enter(self):
        self.launch(echo=COMPACT)
        def manage(enabled):
            self.settings(lambda cfg: cfg["members"]["ben"].update(manage_context=enabled))
        manage(True)
        self.blocked("/compact", change=lambda: manage(False))
        self.assertEqual([key for key, _ in self.keys], ["-l -- '/compact'"])

    def test_selected_compact_goes_to_the_lead_once(self):
        self.launch(lead=True, echo=COMPACT)
        self.delivered("/compact", lead=True)

    def test_clear_needs_a_new_empty_chat(self):
        self.launch(echo=MENU, after=screen("New chat"))
        self.delivered("/clear", manage=True)

    def test_enter_comes_once_however_the_clear_menu_is_drawn(self):
        for name, menu in {"capitalized": CLEAR, "lowercase": LOWER, "mixed": LOWER.replace("select", "Select"), "short": MENU,
                           "none": IDLE, "blank": "", "other model": CLEAR.replace("Example", "Another"),
                           "more rows": LOWER + "\n  /other  Sample"}.items():
            with self.subTest(name):
                self.launch(first=auto_screen(footer=IDLE), echo=menu, after=screen("New chat", footer=IDLE))
                self.received.unlink(missing_ok=True)
                self.delivered("/clear", manage=True)
                self.assertEqual([keys for keys, _ in self.keys], ["-l -- '/clear'", "Enter"])
                self.assertGreaterEqual(self.keys[1][1] - self.keys[0][1], 0.5)

    def test_an_approval_after_typing_never_gets_enter(self):
        for name, ask in {"confirm": LOWER + "\n" + CONFIRM, "grant": agy.GRANT, "command": agy.COMMAND}.items():
            with self.subTest(name):
                self.launch(first=auto_screen(footer=IDLE), echo=ask)
                self.blocked("/clear", manage=True)
                self.assertEqual(len(self.keys), 1)
                self.assertIn("> /clear", self.capture())

    def test_a_draft_gets_no_typing(self):
        self.launch(first=screen(prompt="my draft", footer=IDLE), echo=LOWER)
        self.blocked("/clear", manage=True)
        self.assertEqual(self.keys, [])

    def test_another_target_after_typing_never_gets_enter(self):
        def repin():
            with eng.data() as db:
                loop.value(db, "tmux", ["0", "0"])
        changes = {"pin": repin, "copy mode": lambda: self.tmux("copy-mode", "-t", self.target),
                   "width": lambda: self.tmux("resize-window", "-t", self.target, "-x", "239", "-y", "30"),
                   "process": lambda: self.tmux("respawn-pane", "-k", "-t", self.target, "sleep 60")}
        for name, change in changes.items():
            with self.subTest(name):
                self.launch(first=auto_screen(footer=IDLE), echo=LOWER)
                self.blocked("/clear", manage=True, change=change)
                self.assertEqual(len(self.keys), 1)
            if name != "pin":       # after the last look only tmux itself can still refuse
                with self.subTest(name, late=True):
                    self.launch(first=auto_screen(footer=IDLE), echo=LOWER)
                    self.blocked("/clear", manage=True, before_enter=change)
                    self.assertEqual([keys for keys, _ in self.keys][1:], ["Enter"])

    def test_clear_submits_once_and_accepts_the_native_welcome(self):
        after = screen(WELCOME.replace("\n", "\r\n"), footer=IDLE)
        self.launch(first=auto_screen(footer=IDLE), echo=CLEAR, after=after)
        self.delivered("/clear", manage=True)

    def test_same_screen_after_enter_is_not_clear_proof(self):
        self.launch(echo=MENU)
        code, output = self.run_cli("/clear", manage=True)
        self.assertEqual(code, 5, output)
        self.assertEqual(self.received.read_text().splitlines(), ["/clear"])

    def test_a_confirmation_below_the_menu_blocks_enter(self):
        self.launch(lead=True, echo=COMPACT + "\n" + CONFIRM)
        self.blocked("/compact", lead=True)
        self.assertIn("> /compact", self.capture())

    def test_confirmation_before_delivery_prevents_even_literal_input(self):
        self.launch(lead=True, first=screen(footer=FOOTER + "\r\n" + CONFIRM))
        self.blocked("/compact", lead=True)
        self.assertNotIn("/compact", self.capture())

    def test_the_lead_line_needs_no_exact_echo(self):
        self.launch(lead=True, prefix=" ", echo="Any other row")
        self.delivered(self.notices(), lead=True)

    def test_member_identity_in_lead_pane_prevents_even_literal_input(self):
        self.launch(lead=True, env=("-e", "ENG_MEMBER=ben"))
        self.blocked(self.notices(), lead=True)
        self.assertNotIn("Run:", self.capture())

    def test_repin_after_literal_prevents_enter(self):
        self.launch(lead=True, echo=COMPACT)

        def change():
            with eng.data() as db:
                loop.value(db, "tmux", ["0", "0"])
        self.blocked("/compact", lead=True, change=change)
        self.assertIn("> /compact", self.capture())

    def test_lead_mapping_change_after_literal_prevents_enter(self):
        self.launch(lead=True)

        def change():
            self.settings(lambda cfg: cfg["meta"].pop("lead_panes"))
        self.blocked(self.notices(), lead=True, change=change)
        self.assertIn("Run:", self.capture())
