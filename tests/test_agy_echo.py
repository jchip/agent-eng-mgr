"""Submit a fixed agy line however its private tmux screen draws the text."""
import contextlib
import io
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import SkipTest
from unittest.mock import patch

from test_eng import ROOT, eng
from test_window import Windows
import loop
import window


FIXTURE = r'''
#include <stdio.h>
#include <string.h>
#include <termios.h>

int main(int argc, char **argv) {
    struct termios tty;
    tcgetattr(0, &tty);
    tty.c_lflag &= ~(ECHO | ICANON);
    tty.c_cc[VMIN] = 1;
    tcsetattr(0, TCSANOW, &tty);
    setvbuf(stdout, NULL, _IONBF, 0);
    int c, length = 0, width = 200;
    char draft[512] = "";
    const char *mode = argv[2];
    for (;;) {
        int shown = length >= strlen(argv[3]);
        int wrap = shown && !strcmp(mode, "wrapped");
        int padded = shown && !strncmp(mode, "extra-space", 11);
        int auto_mode = !strcmp(mode, "auto") || !strcmp(mode, "auto-custom");
        int custom_footer = !strcmp(mode, "auto-custom");
        int split = 40;
        while (draft[split - 1] == ' ') split--;
        int footer = wrap ? 5 : 4;
        const char *model = !strcmp(mode, "no-effort") ? "Élan  / MODEL (v8)" : "Example  / MODEL (v7) · medium";
        if (auto_mode) model = "auto · Example MODEL · high";
        printf("\033[2J\033[1;1H");
        if (shown && !strcmp(mode, "busy")) printf("Working (5s · esc to interrupt)");
        printf("\033[2;1H");
        for (int i = 0; i < width; i++) printf("─");
        printf("\033[3;1H");
        if (auto_mode && length == 0)
            printf("\033[94m>\033[0m \033[90mAuto mode: edits & safe commands auto-approved (shift+tab to cycle)\033[0m");
        else printf("> ");
        if (wrap) printf("%.*s\033[4;3H%s", split, draft, draft + split);
        else if (padded) printf(" %s", draft);
        else printf("%s", draft);
        printf("\033[%d;1H", footer);
        for (int i = 0; i < width; i++) printf("─");
        if (custom_footer) {
            printf("\033[%d;1Hcustom-status", footer + 1);
        } else {
            if ((!shown && strcmp(mode, "bare")) || strstr(mode, "normal")) {
                printf("\033[%d;1H? for shortcuts", footer + 1);
            }
            if (shown && !strncmp(mode, "changed-model", 13)) model = "Another  / MODEL (v7) · medium";
            if (shown && !strcmp(mode, "changed-effort")) model = "Example  / MODEL (v7) · xhigh";
            int column = width - (int)strlen(model) + (auto_mode ? 3 : 2);
            if (!strcmp(mode, "misaligned") || (shown && !strcmp(mode, "shifted"))) column--;
            printf("\033[%d;%dH%s", footer + 1, column, model);
        }
        if (shown && !strcmp(mode, "menu")) {
            printf("\033[%d;1HPress Enter to confirm or Esc to cancel", footer + 2);
        }
        int cursor = 3 + length - (wrap ? split : 0) + padded;
        printf("\033[%d;%dH", wrap ? 4 : 3, shown && !strcmp(mode, "cursor-home") ? 3 : cursor);
        c = getchar();
        if (c == EOF) return 0;
        if (c == '\r' || c == '\n') {
            FILE *log = fopen(argv[1], "w");
            if (!log) return 1;
            fputs(draft, log);
            fclose(log);
        } else if (length + 1 < sizeof(draft)) {
            draft[length++] = c;
            draft[length] = '\0';
        }
    }
}
'''


class AgyEcho(Windows):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise SkipTest("C compiler unavailable for the private foreground fixture")
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.agy = Path(temp.name, "agy")
        source = cls.agy.with_suffix(".c")
        source.write_text(FIXTURE)
        subprocess.run([compiler, str(source), "-o", str(cls.agy)], check=True, capture_output=True, timeout=20)

    def dispatch(self, mode, fixed=loop.NEXT, *, supplied=None, pin=True, copy_mode=False, late_pin=False):
        line = str(loop.line(fixed, "ben"))
        received = Path(self.dir, f"received-{mode}")
        self.tmux("set-option", "-t", "t", "default-size", "200x30")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", str(self.agy), str(received), mode, line)
        self.addCleanup(self.tmux, "kill-pane", "-t", pane)
        self.tmux("resize-window", "-t", pane, "-x", "200", "-y", "30")
        self.until(lambda: ("MODEL" in self.tmux("capture-pane", "-p", "-t", pane)
                            or "custom-status" in self.tmux("capture-pane", "-p", "-t", pane)))
        self.settings(lambda cfg: cfg["members"]["ben"].update(
            agent="agy", pane=pane, send=["example"],
            **({"state": [sys.executable, "-c", "print('idle 0 90.0')"]} if mode == "auto-custom" else {})))
        with eng.data() as db:
            loop.value(db, "tmux", window.server(eng.team()) if pin else ["0", "0"])
        if copy_mode:
            self.tmux("copy-mode", "-t", pane)
        argv = [sys.executable, str(Path(ROOT, "eng", "type_line.py")), "--dir", self.team, "--from", "ben",
                "--prompt", ">"]
        if late_pin:
            tmux = window.tmux

            def repin(cfg, *args):
                result = tmux(cfg, *args)
                if args[0] == "if-shell" and " -l -- " in args[-2]:
                    with eng.data() as db:
                        loop.value(db, "tmux", ["0", "0"])
                return result

            with patch.object(window, "tmux", repin), patch.object(sys, "argv", argv[1:]), \
                 patch.object(sys, "stdin", io.StringIO(line)), patch.object(sys, "path", sys.path.copy()), \
                 contextlib.redirect_stdout(io.StringIO()) as stdout, self.assertRaises(SystemExit) as exited:
                runpy.run_path(argv[1], run_name="__main__")
            result = subprocess.CompletedProcess(argv, exited.exception.code, stdout.getvalue(), "")
        else:
            result = subprocess.run(argv, input=line if supplied is None else supplied, capture_output=True, text=True,
                                    timeout=15)
        return result, received, line, pane

    def test_the_drawing_of_the_text_never_holds_enter_back(self):
        for mode, fixed in (("hidden", loop.NEXT), ("normal", loop.NEXT), ("no-effort", loop.NEXT),
                            ("auto", loop.NEXT), ("auto-custom", loop.NEXT),
                            ("wrapped", loop.STOP), ("changed-model", loop.NEXT), ("changed-effort", loop.NEXT), ("shifted", loop.NEXT),
                            ("extra-space", loop.NEXT), ("cursor-home", loop.NEXT), ("busy", loop.NEXT)):
            with self.subTest(mode=mode):
                result, received, line, _ = self.dispatch(mode, fixed)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.until(received.exists)
                self.assertEqual(received.read_text(), line)

    def test_a_confirmation_after_typing_never_gets_enter(self):
        result, received, _, pane = self.dispatch("menu")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse(received.exists())
        self.assertIn("Run: python3", self.tmux("capture-pane", "-p", "-t", pane))

    def test_pin_is_checked_after_the_draft_appears(self):
        result, received, _, pane = self.dispatch("hidden", late_pin=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.until(lambda: "Run: python3" in self.tmux("capture-pane", "-p", "-t", pane))
        self.assertFalse(received.exists())

    def test_initial_bare_footer_copy_mode_and_wrong_pin_never_type(self):
        for mode, options in (("bare", {}), ("hidden", {"copy_mode": True}), ("hidden", {"pin": False})):
            with self.subTest(mode=mode, **options):
                result, received, _, pane = self.dispatch(mode, **options)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(received.exists())
                self.assertNotIn("Run: python3", self.tmux("capture-pane", "-p", "-t", pane))

    def test_an_arbitrary_line_is_refused_before_typing(self):
        result, received, _, pane = self.dispatch("hidden", supplied="Example arbitrary text")
        self.assertEqual(result.returncode, 6, result.stdout + result.stderr)
        self.assertFalse(received.exists())
        self.assertNotIn("Example arbitrary text", self.tmux("capture-pane", "-p", "-t", pane))
