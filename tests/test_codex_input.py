"""Drive the adapter through a synthetic terminal on a disposable tmux server."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
ENG = ROOT / "eng"
SCRIPT = ENG / "agents" / "codex_input.py"
sys.path.insert(0, str(ENG))

from agents import codex_input as process
from agents.codex_input import Frame, _NATIVE
from cli import codex_input as adapter
from domain.values import FixedLine
from store import state
from views.cells import cells
from test_codex_startup_art import screen as startup_screen


BANNER = ">_ OpenAI Codex (v0.1.0)"
PLACEHOLDER = "› Ask Codex to do anything"
FOOTER = "  gpt-0.1-sample high · Context 37% left"
SHORTCUTS = "  ? for shortcuts"
INSTALLED_FOOTER = "  GPT-0.1 Sample high · ~/example · main · Context 37% left"
INSTALLED_SHORTCUTS = "  ← for agents · ? for shortcuts"
INSTALLED_HEADER = f"  {BANNER}\n  ~/example\n\n  Local  ⌃x b cycle"
HISTORICAL_WORK = "• Earlier discussion of background terminals running, timers, and side chat"
CLEAR_DESCRIPTION = "clear the terminal and start a new chat"
OLD = "• Previous answer"
FIXTURE = '''
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time
import tty

old, banner, placeholder, footer, shortcuts = sys.argv[2:7]
mode = sys.argv[7]
log = Path(sys.argv[1])
tty.setraw(0)
draft = ""
draft_at = 0
history = old
continuation = False
at_end = False

def draw():
    menu = ""
    if draft.startswith("/") and mode != "no-menu" and not continuation:
        marker = "  " if mode == "unselected" else "› "
        command = "/clear-extra" if mode == "wrong-menu" else draft
        description = "clear the terminal and start a new chat" if draft == "/clear" else "example description"
        menu = marker + command + "  " + description + "\\r\\n\\r\\n"
    shown = (draft + "x" if mode == "bad-echo" and draft else draft)
    if draft and mode == "suffix-partial":
        shown = draft[:-1]
    if draft and mode == "partial-redraw" and not log.with_name("finish-redraw").exists():
        shown = draft[:-1]
    if draft and at_end and mode == "suffix-changed":
        shown = draft[:-1] + "!"
    row = "› " + shown if draft else placeholder
    if not draft and mode == "native-welcome":
        row = placeholder[:2] + "\\x1b[2m" + placeholder[2:] + "\\x1b[22m"
    x = 2 + len(draft)
    if mode == "cursor-changed" and draft:
        x -= 1
    if draft and mode == "cursor-redraw" and not log.with_name("finish-redraw").exists():
        x = 2
    if mode.startswith("suffix") and draft and not at_end:
        x = min(42, x - 1)
        style = "\\x1b[38;2;7;120;20m" if mode == "suffix-unhighlighted" else "\\x1b[7m"
        row = row[:x] + style + row[x:] + "\\x1b[0m"
    visible_history = history + "\\r\\n" if at_end and mode == "suffix-layout" else history
    visible_footer = footer.replace("37%", "38%") if at_end and mode == "suffix-footer" else footer
    above = visible_history + "\\r\\n\\r\\n" + menu
    text = above + row + "\\r\\n\\r\\n" + visible_footer
    if not draft:
        text += "\\r\\n" + shortcuts
    elif mode == "solo-warning" or (mode == "native-welcome" and "⚠" in shortcuts):
        column = shortcuts.index("⚠")
        text += "\\r\\n" + " " * column + shortcuts[column:]
    y = 1 + above.count("\\n")
    if continuation:
        text = above + row + "\\r\\n  \\r\\n\\r\\n" + footer
        y, x = y + 1, 2
    os.write(1, ("\\x1b[2J\\x1b[H" + text + f"\\x1b[{y};{x + 1}H").encode())

draw()
while data := os.read(0, 4096):
    while key := next((key for key in (b"\\x1b[F", b"\\x1b[4~", b"\\x1bOF") if data.startswith(key)), None):
        with log.with_name("end-events").open("a") as f:
            f.write(draft + "\\n")
        data = data[len(key):]
        if mode != "suffix-stuck":
            time.sleep(0.15)
            at_end = True
            draw()
    command, enter, rest = data.partition(b"\\r")
    if command:
        with log.with_name("paste-events").open("a") as f:
            f.write(command.decode() + "\\n")
        draft += command.decode()
        draft_at = time.monotonic()
        if mode.startswith("helper"):
            # Like a status helper: a child in the same foreground job.
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
            subprocess.Popen(["sleep", mode.partition(" ")[2]])
        if rest:
            raise RuntimeError("multiple writes")
        draw()
        if mode in ("partial-redraw", "cursor-redraw"):
            release = log.with_name("finish-redraw")
            while not release.exists() and not select.select([0], [], [], 0.02)[0]:
                pass
            if release.exists():
                draw()
    if enter:
        with log.with_name("enter-events").open("a") as f:
            f.write((draft + "\\n") * (1 + rest.count(b"\\r")))
        if mode == "linger":
            continue
        if mode == "newline" or (mode == "paste-burst" and time.monotonic() - draft_at < 0.6):
            continuation = True
            draw()
            continue
        if mode == "slow-submit":
            time.sleep(0.7)
        with log.open("a") as f:
            f.write(draft + "\\n")
        if draft == "/clear" and mode != "stale-clear":
            if mode == "slow-clear":
                release = log.with_name("allow-clear")
                while not release.exists():
                    time.sleep(0.02)
            history = banner
            if mode != "low-clear":
                footer = footer.replace("37%", "100%")
            if mode == "stale-transcript":
                history += "\\r\\n" + old
        elif mode == "native-welcome":
            history += "\\r\\n• Prior answer"
        draft = ""
        at_end = False
        draw()
'''


class FrameChecks(unittest.TestCase):
    def frame(self, above=OLD, prompt=PLACEHOLDER, below=FOOTER + "\n" + SHORTCUTS, x=2, width=240):
        rows = tuple((above + "\n\n" + prompt + "\n\n" + below).split("\n"))
        return Frame(rows, above.count("\n") + 2, x, width, 24)

    def test_only_default_idle_composer(self):
        self.assertTrue(self.frame().idle())
        for kwargs in ({"prompt": "› a draft"}, {"x": 3}, {"below": "  gpt-0.1-sample"},
                       {"above": "• 1 background terminal running"}, {"above": "• timer running"},
                       {"above": "• Side chat"}, {"below": FOOTER + "\nPress Enter to confirm"},
                       {"below": FOOTER + "\n" + SHORTCUTS + "\n  Unknown panel"},
                       {"below": FOOTER + " · Context 100% left\n" + SHORTCUTS}):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(self.frame(**kwargs).idle())

    def test_installed_footer_ignores_work_text_and_rejects_live_status(self):
        status = "• 1 background terminal running · /ps to view · /stop to close"
        history = status + "\n\n" + HISTORICAL_WORK
        below = INSTALLED_FOOTER + "\n" + INSTALLED_SHORTCUTS
        self.assertTrue(self.frame(above=history, below=below).idle())
        for active in (status, "Side chat", "• timer running",
                       "• Working (3s • esc to interrupt)"):
            with self.subTest(active=active):
                self.assertFalse(self.frame(above=history + "\n\n" + active, below=below).idle())
        self.assertFalse(self.frame(below=below.replace("~/example", "unsupported")).idle())
        self.assertFalse(self.frame(below=below.replace("← for agents", "Side chat")).idle())

    def test_installed_echo_preserves_location_and_accepts_removed_shortcuts(self):
        line = "Run: example"
        idle = self.frame(below=INSTALLED_FOOTER + "\n" + INSTALLED_SHORTCUTS)
        echo = self.frame(prompt="› " + line, x=2 + len(line), below=INSTALLED_FOOTER)
        self.assertTrue(echo.echo(idle, line, 2 + len(line)))
        for fragment, replacement in (("~/example", "~/other"), ("main", "topic"), ("37%", "38%")):
            with self.subTest(fragment=fragment):
                changed = echo._replace(rows=tuple(row.replace(fragment, replacement) for row in echo.rows))
                self.assertFalse(changed.echo(idle, line, 2 + len(line)))

    def save_frames(self):
        line = FixedLine("save", "worker", program="/example/eng.py", folder="/example")
        end = 2 + cells(line)
        return (line, self.frame(), self.frame(prompt="› " + line[:-3], x=end, below=FOOTER),
                self.frame(prompt="› " + line, x=end, below=FOOTER))

    def notices_frames(self):
        line = FixedLine("notices", "owner", program=f"/example/{'p' * 64}/eng.py", folder="/example/team")
        history = "\n".join(f"• Earlier answer {i}" for i in range(38))
        idle = self.frame(above=history, below=INSTALLED_FOOTER + "\n" + INSTALLED_SHORTCUTS,
                          width=190)._replace(height=43, lead=True)
        exact = idle._replace(x=2 + cells(line), rows=(*idle.rows[:idle.y], "› " + line, "", INSTALLED_FOOTER, ""))
        self.assertEqual((exact.y, exact.x), (39, 136))
        return line, idle, exact._replace(x=idle.x), exact

    def test_full_notices_echo_waits_for_the_cursor_redraw(self):
        line, idle, stale, exact = self.notices_frames()
        delivery = Mock(deadline=9)
        delivery.capture.side_effect = [stale, stale, exact]
        with patch.object(process, "time", Mock(monotonic=lambda: 0)):
            self.assertEqual(process.wait_for_echo(delivery, "pane", idle, line, exact.x, cells), exact)
        self.assertEqual(delivery.capture.call_count, 3)
        delivery.send.assert_not_called()

    def test_stale_cursor_redraw_refuses_other_changes(self):
        line, idle, stale, exact = self.notices_frames()
        y = stale.y
        changed = (
            ("working timer", (*stale.rows[:y - 2], "• Working (4s • esc to interrupt)", *stale.rows[y - 1:])),
            ("history shift", (*stale.rows[:y - 2], "", stale.rows[y - 2], *stale.rows[y:])),
            ("footer", (*stale.rows[:y + 2], INSTALLED_FOOTER.replace("37%", "38%"), "")),
            ("draft", (*stale.rows[:y], "› " + line + "x", *stale.rows[y + 1:])),
        )
        for label, rows in changed:
            for earlier in ([], [stale]):
                with self.subTest(change=label, earlier_stale=bool(earlier)):
                    invalid = stale._replace(rows=rows, x=exact.x if earlier else stale.x)
                    delivery = Mock(deadline=9)
                    delivery.capture.side_effect = [*earlier, invalid, exact]
                    with patch.object(process, "time", Mock(monotonic=lambda: 0)), self.assertRaises(process.Refused):
                        process.wait_for_echo(delivery, "pane", idle, line, exact.x, cells)
                    self.assertEqual(delivery.capture.call_count, len(earlier) + 1)
                    delivery.send.assert_not_called()

    def test_incomplete_echo_cannot_wait_past_existing_bound(self):
        line, idle, partial, exact = self.save_frames()
        stale = exact._replace(x=idle.x)
        cases = ((partial, 0.08, 0), (partial, 9, 0), (partial, 9, 1.5), (stale, 0.08, 0), (stale, 9, 1.5))
        for redraw, deadline, capture_delay in cases:
            with self.subTest(cursor=redraw.x, deadline=deadline, capture_delay=capture_delay):
                now = 0.0
                bound = min(deadline, 1.5)
                observed = []

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                def capture(_):
                    nonlocal now
                    observed.append(now)
                    if len(observed) > 1:
                        now += capture_delay
                    return redraw if now < bound else exact

                delivery = Mock(deadline=deadline)
                delivery.capture.side_effect = capture
                with patch.object(process, "time", Mock(monotonic=lambda: now, sleep=sleep)):
                    with self.assertRaisesRegex(process.Refused, "exact Codex echo"):
                        process.wait_for_echo(delivery, "pane", idle, line, exact.x, cells)
                self.assertGreater(len(observed), 1)
                self.assertLess(observed[-1], bound)
                self.assertGreaterEqual(now, bound)
                delivery.send.assert_not_called()

    def test_partial_echo_refuses_unverified_composer_or_draft_change(self):
        line, idle, partial, exact = self.save_frames()
        prefix = line[:-3]
        cases = (
            ("different draft", self.frame(prompt="› " + prefix + "!", x=exact.x, below=FOOTER)),
            ("cursor", partial._replace(x=exact.x - 1)),
            ("width", partial._replace(width=partial.width - 1)),
            ("height", partial._replace(height=partial.height - 1)),
            ("composer row", self.frame(above=OLD + "\n", prompt="› " + prefix, x=exact.x, below=FOOTER)),
            ("transcript", self.frame(above="• Other answer", prompt="› " + prefix, x=exact.x, below=FOOTER)),
            ("footer", self.frame(prompt="› " + prefix, x=exact.x, below=FOOTER.replace("37%", "38%"))),
            ("pane", process.Refused("tmux pane changed before capture")),
        )
        for name, invalid in cases:
            for earlier in ([], [partial]):
                with self.subTest(change=name, earlier_partial=bool(earlier)):
                    delivery = Mock(deadline=time.monotonic() + 9)
                    delivery.capture.side_effect = [*earlier, invalid, exact]
                    with patch.object(process.time, "sleep"), self.assertRaises(process.Refused):
                        process.wait_for_echo(delivery, "pane", idle, line, exact.x, cells)
                    self.assertEqual(delivery.capture.call_count, len(earlier) + 1)
                    delivery.send.assert_not_called()

        for next_frame in (idle, self.frame(prompt="› " + prefix[:-1], x=exact.x, below=FOOTER),
                           self.frame(above=OLD + "\n", prompt="› " + line, x=exact.x, below=FOOTER),
                           exact._replace(rows=("", OLD, *exact.rows[2:]))):
            with self.subTest(next_frame=next_frame):
                delivery = Mock(deadline=time.monotonic() + 9)
                delivery.capture.side_effect = [partial, next_frame, exact]
                with patch.object(process.time, "sleep"), self.assertRaises(process.Refused):
                    process.wait_for_echo(delivery, "pane", idle, line, exact.x, cells)
                self.assertEqual(delivery.capture.call_count, 2)
                delivery.send.assert_not_called()

    def test_submission_requires_a_new_empty_composer_at_the_cursor(self):
        line = "Run: example"
        self.assertTrue(self.frame(above="› " + line).submitted())
        busy = self.frame(above="› " + line + "\n\n• Working (3s • esc to interrupt)",
                          below=FOOTER + "\n  esc to interrupt")
        self.assertTrue(busy.submitted())
        self.assertFalse(self.frame(prompt="› " + line, x=2 + len(line)).submitted())
        self.assertFalse(self.frame(above="› " + line, prompt="", below=FOOTER).submitted())
        self.assertFalse(self.frame(below="Press enter to confirm or esc to cancel").submitted())

    def test_installed_fresh_header_requires_location_and_local_mode(self):
        below = INSTALLED_FOOTER.replace("37%", "100%") + "\n" + INSTALLED_SHORTCUTS
        self.assertTrue(self.frame(above=INSTALLED_HEADER, below=below).fresh())
        for bad in (BANNER, INSTALLED_HEADER.replace("~/example", "~/other"),
                    INSTALLED_HEADER.replace("Local", "Side chat"),
                    INSTALLED_HEADER + "\n• Earlier thread ID: example"):
            with self.subTest(bad=bad):
                self.assertFalse(self.frame(above=bad, below=below).fresh())
        self.assertTrue(self.frame(above=INSTALLED_HEADER, below=below.replace("100%", "37%")).fresh())

    def test_selected_slash_token_and_exact_echo(self):
        for line in ("/clear", "/compact"):
            with self.subTest(line=line):
                description = CLEAR_DESCRIPTION if line == "/clear" else "example description"
                above = OLD + "\n\n› " + line + "  " + description
                echo = self.frame(above=above, prompt="› " + line, x=2 + len(line), below=FOOTER)
                self.assertTrue(echo.echo(self.frame(), line, 2 + len(line)))
                for bad in (echo._replace(x=echo.x - 1), echo._replace(width=120),
                            self.frame(above=above.replace("› ", "  "), prompt="› " + line, x=echo.x),
                            self.frame(above=above.replace(line, line + "-extra"), prompt="› " + line, x=echo.x),
                            self.frame(above=above, prompt="› " + line + " ", x=echo.x),
                            self.frame(above=above, prompt="› " + line + "\n  more", x=echo.x)):
                    self.assertFalse(bad.echo(self.frame(), line, 2 + len(line)))

    def test_selection_must_extend_from_inside_the_command_to_its_end(self):
        prefix = "› Run: example"
        row = prefix + " suffix"
        frame = self.frame(prompt=row, x=len(prefix))
        self.assertEqual(frame.selection_prefix(prefix + "\x1b[7m suffix\x1b[0m"), prefix)
        for styled in (prefix + "\x1b[7m suf\x1b[27mfix", "\x1b[7m" + row,
                       prefix + "\x1b[38;2;7;1;2m suffix", prefix + "\x1b[7m changed"):
            with self.subTest(styled=styled):
                self.assertEqual(frame.selection_prefix(styled), "")

    def test_blank_chat_is_judged_by_its_view_at_any_context(self):
        full = FOOTER.replace("37%", "100%") + "\n" + SHORTCUTS
        self.assertFalse(self.frame(below=full).fresh())
        boxed = "╭──╮\n│ " + BANNER + " │\n│ model: sample │\n│ directory: ~ │\n╰──╯"
        self.assertTrue(self.frame(above=boxed, below=full).fresh())
        self.assertTrue(self.frame(above=BANNER).fresh())
        self.assertFalse(self.frame(above=BANNER + "\n" + OLD, below=full).fresh())
        self.assertFalse(self.frame(above=BANNER + "\n• Thread ID: sample", below=full).fresh())
        self.assertFalse(self.frame(above=BANNER, below=full, prompt="›").fresh())

    def test_a_foreground_job_is_missing_helped_or_in_conflict(self):
        root, wrapper, native, helper = 10, 11, 12, 13
        table = {1: (0, 1, 0, "??"), root: (1, 10, 10, "t"), wrapper: (root, 10, 10, "t"), native: (wrapper, 10, 10, "t")}
        names = {native: "codex"}
        def job(**changed):
            rows = {**table, **{int(k[1:]): v for k, v in changed.items()}}
            with patch.object(process, "_executable", lambda pid: names.get(pid, "sh")):
                return process.foreground(root, "t", {k: v for k, v in rows.items() if v})
        self.assertEqual(job(), (native, (native, wrapper, root)))
        with self.assertRaises(process.ForegroundMissing):
            job(p11=None)                               # the listing lost the wrapper, so the chain is cut
        with self.assertRaises(process.ForegroundHelper):
            job(p13=(native, 10, 10, "t"))
        for conflict in (dict(p13=(1, 10, 10, "t")), dict(p13=(root, 10, 10, "t")), dict(p10=(1, 10, 10, "u"))):
            with self.subTest(conflict=conflict), self.assertRaises(process.ForegroundConflict) as raised:
                job(**conflict)
            self.assertNotIsInstance(raised.exception, process.ForegroundHelper)
        names[helper] = "codex"
        with self.assertRaises(process.ForegroundConflict) as raised:
            job(p13=(native, 10, 10, "t"))
        self.assertNotIsInstance(raised.exception, process.ForegroundHelper)

    def test_native_executable_names(self):
        for name in ("codex", "codex-aarch64-apple-darwin", "codex-x86_64-unknown-linux-musl"):
            self.assertIsNotNone(_NATIVE.fullmatch(name))
        for name in ("safesh", "node", "codex.js", "not-codex", "codex-other"):
            self.assertIsNone(_NATIVE.fullmatch(name))


@unittest.skipUnless(shutil.which("tmux"), "tmux is required for terminal fixtures")
class TmuxDelivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.socket = self.path / "socket"
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE", "ENG_MEMBER")}
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "example", "-x", "240", "-y", "24", "cat")
        self.addCleanup(self.tmux, "kill-server", check=False)
        self.cfg = {"meta": {"project": "example", "lead": ["owner"], "tmux": str(self.socket)},
                    "levels": ["low"], "kinds": {"look": {"level": "low", "helper": "owner"}},
                    "members": {k: {"name": k, "group": "example", "levels": ["low"]}
                                for k in ("worker", "other")}}
        self.configure()
        self.script = self.path / "fixture.py"
        self.script.write_text(FIXTURE)
        self.log = self.path / "received"
        self.wrapper = self.path / "safesh"
        self.wrapper.write_text('#!/bin/sh\n"$@"\n')
        self.wrapper.chmod(0o700)
        with sqlite3.connect(self.path / "eng.db") as db:
            state.create(db)
        self.pin(self.tmux("display-message", "-p", "#{pid} #{start_time}").split())

    def tmux(self, *args, check=True):
        return subprocess.run(["tmux", "-S", str(self.socket), *args], env=self.env, check=check,
                              capture_output=True, text=True, timeout=5).stdout.strip()

    def pin(self, pin):
        with sqlite3.connect(self.path / "eng.db") as db:
            state.value(db, "tmux", pin)

    def configure(self):
        (self.path / "team.json").write_text(json.dumps(self.cfg))

    def pane(self, marker="worker", mode="normal", above=OLD, width=240, wrapper=False, footer=None, installed=False,
             warning=""):
        header = INSTALLED_HEADER if installed else BANNER
        if footer is None:
            footer = INSTALLED_FOOTER if installed else FOOTER
        shortcuts = INSTALLED_SHORTCUTS if installed else SHORTCUTS
        shortcuts += warning.rjust(width - len(shortcuts)) if warning else ""
        command = [sys.executable, str(self.script), str(self.log), above.replace("\n", "\r\n"),
                   header.replace("\n", "\r\n"), PLACEHOLDER, footer, shortcuts, mode]
        if wrapper:
            command.insert(0, str(self.wrapper))
        env = ("-e", "ENG_MEMBER=" + marker) if marker else ("-e", "SAMPLE=ENG_MEMBER=worker")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", *env, *command)
        self.tmux("resize-window", "-t", pane, "-x", str(width), "-y", "24")
        until = time.monotonic() + 3
        while PLACEHOLDER not in self.tmux("capture-pane", "-p", "-t", pane):
            self.assertLess(time.monotonic(), until)
            time.sleep(0.03)
        return pane

    def line(self, action, who="worker"):
        """The line as Codex shows it. send() gives the adapter the plain one."""
        return FixedLine(action, who, program=str(ENG / "eng.py"), folder=str(self.path)).labelled("example")

    def send(self, text, *args, who="worker", fixture=True, seam=""):
        if fixture:
            # Substitute only the executable classifier for the Python fixture.
            # The kernel still supplies pane ancestry, environment, job and birth tokens.
            driver = """import os, sqlite3, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
from agents import codex_input as probe
from cli import codex_input as a
a._LOCK_DIR = Path(sys.argv.pop(1))
actual = probe._executable
probe._executable = lambda pid: '/fixture/codex' if 'python' in Path(actual(pid)).name.lower() else actual(pid)
a._LIMIT = 2.5
""" + seam + "\nraise SystemExit(a.main())"
            command = [sys.executable, "-c", driver, str(ENG), str(self.path / "locks")]
        else:
            command = [sys.executable, str(SCRIPT)]
        return subprocess.run([*command, "--dir", str(self.path), "--from", who, *args],
                              env=self.env, input=FixedLine.unlabelled(text), capture_output=True, text=True, timeout=11)

    def received(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def missing_process(self, observations, *panes, children=False):
        pids = tuple(int(self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")) for pane in panes)
        return f"""process_table = probe.process_table
observations = 0
def observe(run):
    global observations
    observations += 1
    (a._LOCK_DIR.parent / 'observations').write_text(str(observations))
    table = process_table(run)
    if observations in {observations!r}:
        pids = [pid for pid, row in table.items() if row[0] in {pids!r}] if {children!r} else {pids!r}
        for pid in pids:
            table.pop(pid, None)
    return table
probe.process_table = observe
"""

    def test_first_fixed_line_in_a_native_welcome_pastes_and_submits_once(self):
        self.check_native_welcome(FOOTER)

    def test_first_fixed_line_with_only_the_warning_left_after_paste(self):
        self.check_native_welcome("  gpt-0.1-sample high", "⚠ 2 warnings · f2 to view")

    def check_native_welcome(self, model, warning=""):
        thread = "01901234-5678-7abc-8def-0123456789ab"
        self.pane(installed=True, mode="native-welcome", above=INSTALLED_HEADER,
                  footer=f"{model} · {thread} · Ready", warning=warning)
        seam = """
from agents import codex_layout, codex_queue
a._LIMIT = 9
invocation = codex_layout._invocation
codex_layout._invocation = lambda pid: ([b"codex", *map(os.fsencode, codex_layout.LAUNCH_OPTIONS)], invocation(pid)[1])
codex_queue._local_binary = lambda *args: ("/fixture/codex",)
run = a.Delivery.run
def fixture_run(self, *words, **kwargs):
    if words[:2] == ("/fixture/codex", "queue"):
        raise AssertionError("the welcome must reach the composer before probing the queue")
    return run(self, *words, **kwargs)
a.Delivery.run = fixture_run
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
        self.assertEqual(self.received(), [line])
        for name in ("paste-events", "enter-events"):
            self.assertEqual((self.path / name).read_text().splitlines(), [line])

    def test_a_passive_warning_count_allows_fixed_lines_and_a_verified_clear(self):
        warning = "⚠ 1 warning · f2 to view"
        for installed in (False, True):
            with self.subTest(installed=installed):
                pane = self.pane(installed=installed, warning=warning)
                lines = [self.line("next"), "/clear", self.line("next")]
                for line in lines:
                    self.assertIn(warning, self.tmux("capture-pane", "-p", "-t", pane))
                    result = self.send(line)
                    self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
                self.assertEqual(self.received(), lines)
                self.tmux("kill-pane", "-t", pane)
                self.log.unlink()
        self.pane(installed=True, warning="⚠ 1 warnings · f2 to view")
        self.assertEqual(self.send(self.line("next")).returncode, 2)
        self.assertEqual(self.received(), [])

    def test_fixed_next_submits_when_the_startup_warning_stays_without_shortcuts(self):
        startup = startup_screen(width=240)
        above = "\n".join(("", BANNER, startup[2], *startup[14:29], startup[36]))
        self.check_warning_echo(above, startup[41])

    def test_fixed_next_submits_after_prior_work_when_only_the_warning_stays(self):
        self.check_warning_echo(OLD, INSTALLED_FOOTER)

    def check_warning_echo(self, above, footer):
        warning = "⚠ 1 warning · f2 to view"
        pane = self.pane(above=above, footer=footer, installed=True, warning=warning, mode="solo-warning")
        idle_row = self.tmux("capture-pane", "-p", "-t", pane).splitlines()[-1]
        self.assertTrue(idle_row.startswith(INSTALLED_SHORTCUTS))
        self.assertTrue(idle_row.endswith(warning))

        line = self.line("next")
        result = self.send(line)
        self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
        self.assertEqual(self.received(), [line])
        for name in ("paste-events", "enter-events"):
            self.assertEqual((self.path / name).read_text().splitlines(), [line])
        self.assertFalse((self.path / "end-events").exists())
        self.assertEqual(self.tmux("capture-pane", "-p", "-t", pane).splitlines()[-1], idle_row)

    def test_missing_member_process_is_observed_once_more_before_input(self):
        pane = self.pane(mode="paste-burst")
        line = self.line("next")
        result = self.send(line, seam=self.missing_process((1, 3, 5), pane))
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.path / "observations").read_text(), "6")
        self.assertEqual(self.received(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])

    def test_missing_native_child_is_observed_again_before_enter(self):
        pane = self.pane(wrapper=True)
        line = self.line("next")
        result = self.send(line, seam=self.missing_process((3,), pane, children=True))
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual((self.path / "observations").read_text(), "4")
        self.assertEqual(self.received(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])

    def test_persistent_missing_member_process_refuses_after_one_fresh_observation(self):
        for missing, count, code in (((1, 2), 2, 4), ((3, 4), 4, 5)):
            with self.subTest(missing=missing):
                pane = self.pane()
                line = self.line("next")
                result = self.send(line, seam=self.missing_process(missing, pane))
                self.assertEqual(result.returncode, code, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), str(count))
                screen = self.tmux("capture-pane", "-p", "-t", pane)
                self.assertIn(PLACEHOLDER if code == 4 else "› " + line, screen)
                self.assertEqual(self.received(), [])
                self.assertFalse((self.path / "enter-events").exists())
                self.tmux("kill-pane", "-t", pane)

    def test_ambiguous_member_placement_refuses_on_either_observation(self):
        other = self.pane()
        pane = self.pane()
        for seam, count in ((self.missing_process((2,), pane), "1"),
                            (self.missing_process((1,), other, pane), "2")):
            with self.subTest(count=count):
                result = self.send(self.line("next"), seam=seam)
                self.assertEqual(result.returncode, 4, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), count)
                self.assertEqual(self.received(), [])
                self.assertFalse((self.path / "enter-events").exists())

    def test_missing_member_process_does_not_retry_past_probe_errors(self):
        other = self.pane(marker="other")
        pane = self.pane()
        pid = self.tmux("display-message", "-p", "-t", other, "#{pane_pid}")
        for error in ("PermissionError", "probe.ForegroundConflict"):
            with self.subTest(error=error):
                seam = self.missing_process((1,), pane) + f"""foreground = probe.foreground
def inspect(root, tty, table):
    if observations == 1 and root == {pid}:
        raise {error}
    return foreground(root, tty, table)
probe.foreground = inspect
"""
                result = self.send(self.line("next"), seam=seam)
                self.assertEqual(result.returncode, 4, result)
                self.assertIn("no unique foreground", result.stdout)
                self.assertEqual((self.path / "observations").read_text(), "1")
                self.assertEqual(self.received(), [])

    def recover(self, line, seam=""):
        """Another look takes time, so these cases get more of the real deadline than the other fixtures."""
        return self.send(line, seam="a._LIMIT = 6\n" + seam)

    def refuses_enter(self, result, line, *reasons):
        """The text stands in the composer, and Enter never came."""
        self.assertEqual(result.returncode, 5, result)
        for reason in (*reasons, "before Enter"):
            self.assertIn(reason, result.stdout)
        self.assertEqual((self.path / "paste-events").read_text().splitlines(), [line])
        self.assertFalse((self.path / "enter-events").exists())

    def enters_once(self, result, line):
        self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
        for events in ("paste-events", "enter-events"):
            self.assertEqual((self.path / events).read_text().splitlines(), [line])

    def failing(self, pane, looks, body, name="member_markers", native=False):
        """Make one probe of a pane's process fail in the numbered process listings."""
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        return self.missing_process((), pane) + f"""real_{name} = probe.{name}
def fail_{name}(pid):
    if pid == {pid} and observations in {looks!r}:
        {body}
    return real_{name}(pid)
probe.{name} = fail_{name}
"""

    def test_a_short_helper_in_the_codex_job_does_not_lose_enter(self):
        for wrapper in (False, True):
            with self.subTest(wrapper=wrapper):
                pane = self.pane(mode="helper 1.2", wrapper=wrapper)
                line = self.line("next")
                self.enters_once(self.recover(line), line)
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_a_helper_that_stays_refuses_enter(self):
        self.pane(mode="helper 5")
        line = self.line("next")
        self.refuses_enter(self.recover(line), line, "no unique foreground", "A child of Codex shares its foreground job")

    def test_one_failed_read_of_the_pinned_process_does_not_lose_enter(self):
        for name, body in (("member_markers", "raise OSError('process arguments changed')"), ("member_markers", "return set()"),
                           ("_executable", "raise OSError('foreground executable unavailable')")):
            with self.subTest(name=name, body=body):
                pane = self.pane()
                line = self.line("next")
                self.enters_once(self.recover(line, self.failing(pane, (3,), body, name)), line)
                self.assertEqual((self.path / "observations").read_text(), "4")
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_one_failed_read_of_the_wrapper_or_birth_does_not_lose_enter(self):
        for wrapper in (True, False):
            with self.subTest(wrapper=wrapper):
                pane = self.pane(wrapper=wrapper)
                line = self.line("next")
                seam = self.failing(pane, (3,), "raise OSError('process arguments changed')")
                if not wrapper:
                    seam = self.missing_process((), pane) + """started = a.process_started
a.process_started = lambda pid: None if observations == 3 else started(pid)
"""
                self.enters_once(self.recover(line, seam), line)
                self.tmux("kill-pane", "-t", pane)
                for events in ("paste-events", "enter-events"):
                    (self.path / events).unlink()

    def test_an_unreadable_unrelated_pane_does_not_stop_the_second_look(self):
        other = self.pane(marker="other")
        pane = self.pane()
        line = self.line("next")
        seam = self.failing(other, range(9), "raise PermissionError('unrelated')")
        miss = self.missing_process((3,), pane).replace("def observe", "def observe_pinned").replace("= observe\n", "= observe_pinned\n")
        self.enters_once(self.recover(line, miss + seam.partition("probe.process_table = observe\n")[2]), line)

    def test_a_slow_second_look_does_not_lose_enter(self):
        pane = self.pane()
        line = self.line("next")
        seam = self.missing_process((3,), pane) + """listed = probe.process_table
def slow(run):
    if observations == 3:
        import time
        time.sleep(0.4)
    return listed(run)
probe.process_table = slow
"""
        self.enters_once(self.recover(line, seam), line)

    def test_a_second_failed_look_names_its_reason(self):
        for name, body, reason in (("member_markers", "raise OSError('changed')", "changed"),
                                   ("member_markers", "return set()", "shows no name"),
                                   ("_executable", "raise OSError('unavailable')", "unavailable")):
            with self.subTest(name=name, body=body):
                pane = self.pane()
                line = self.line("next")
                self.refuses_enter(self.recover(line, self.failing(pane, (3, 4), body, name)), line, "no unique foreground", reason)
                self.assertEqual((self.path / "observations").read_text(), "4")
                self.tmux("kill-pane", "-t", pane)
                (self.path / "paste-events").unlink()

    def test_a_denied_or_conflicting_look_is_not_repeated_before_enter(self):
        for name, body, reason in (("member_markers", "raise PermissionError('denied')", "denied"),
                                   ("member_markers", "return {'other'}", "no unique foreground"),
                                   ("member_markers", "return {'worker', 'other'}", "conflicting environment")):
            with self.subTest(body=body):
                pane = self.pane()
                line = self.line("next")
                self.refuses_enter(self.recover(line, self.failing(pane, (3,), body, name)), line, reason)
                self.assertEqual((self.path / "observations").read_text(), "3")
                self.tmux("kill-pane", "-t", pane)
                (self.path / "paste-events").unlink()

    def test_a_second_claim_during_the_second_look_refuses_enter(self):
        other = self.pane(marker="other")
        pane = self.pane()
        line = self.line("next")
        seam = self.missing_process((3,), pane) + self.failing(other, (4,), "return {'worker'}").partition("probe.process_table = observe\n")[2]
        self.refuses_enter(self.recover(line, seam), line, "2 panes show its name")

    def test_changed_member_process_after_a_missing_observation_refuses_enter(self):
        pane = self.pane()
        seam = self.missing_process((3,), pane) + """started = a.process_started
def identity(pid):
    return started(pid) if observations < 4 else ['replacement']
a.process_started = identity
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("placement or process changed", result.stdout)
        self.assertIn("before Enter", result.stdout)
        self.assertEqual((self.path / "observations").read_text(), "4")
        self.assertIn("› " + line, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])
        self.assertFalse((self.path / "enter-events").exists())

    def test_next_save_and_stop_once_each_through_a_wrapper(self):
        pane = self.pane(wrapper=True)
        root = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        wrong = self.send(self.line("next"), "--pid", root)
        self.assertEqual(wrong.returncode, 4, wrong)
        for action in ("next", "save", "stop"):
            line = self.line(action)
            result = self.send(line + "\n")
            self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
        self.assertEqual(self.received(), [self.line(a) for a in ("next", "save", "stop")])

    def test_the_project_stands_before_run_only_when_it_is_safe_and_fits(self):
        plain = f"Run: python3 {ENG}/eng.py next --dir {self.path} --from worker"
        fits = 2 + len("(example) " + plain) + 2
        for project, width, shown in (("example", 240, "(example) " + plain), ("a" * 40, 240, f"({'a' * 40}) {plain}"),
                                      ("a" * 41, 240, plain), ("two words", 240, plain), ("x) rm; '#{pid}' (y", 240, plain),
                                      ("example", fits, "(example) " + plain), ("example", fits - 1, plain)):
            with self.subTest(project=project, width=width):
                self.cfg["meta"]["project"] = project
                self.configure()
                self.log.unlink(missing_ok=True)
                pane = self.pane(width=width)
                result = self.send(plain)
                self.assertEqual((result.returncode, result.stdout), (0, "typed\n"), result)
                self.assertEqual(self.received(), [shown])
                self.tmux("kill-pane", "-t", pane)

    def test_a_label_on_stdin_is_refused(self):
        self.pane()
        for text in (f"({name}) {FixedLine.unlabelled(self.line('next'))}" for name in ("example", "other")):
            seam = f"import io; os.read = lambda fd, size, rows=[{text!r}.encode(), b'']: rows.pop(0)"
            self.assertEqual(self.send("", seam=seam).returncode, 6)
        self.assertEqual(self.received(), [])

    def test_rejects_foreign_raw_approval_and_multiline_input(self):
        self.pane()
        for line in (self.line("next", "other"), "yes", "Enter", "/approve", " /clear", "/clear ",
                     "/compact", "/clear\n\n", "/clear\r\n", "/clear\x00", self.line("later")):
            with self.subTest(line=line):
                result = self.send(line, fixture=False)
                self.assertEqual(result.returncode, 6, result)
        self.assertEqual(self.received(), [])

    def test_pid_pin_and_actual_foreground_executable(self):
        pane = self.pane()
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        result = self.send(self.line("next"), "--pid", pid, fixture=False)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("foreground Codex", result.stdout)
        result = self.send(self.line("next"), "--pid", pid)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [self.line("next")])

    def test_duplicate_marker_and_numeric_fallback_refuse(self):
        pane = self.pane(marker="")
        self.cfg["members"]["worker"]["pane"] = pane
        self.configure()
        self.assertEqual(self.send("/clear").returncode, 4)
        self.pane()
        self.pane()
        self.assertEqual(self.send("/clear").returncode, 4)
        self.assertEqual(self.received(), [])

    def test_member_skips_unrelated_shell_environment_and_inaccessible_codex(self):
        shell = self.tmux("display-message", "-p", "-t", "example:0", "#{pane_pid}")
        unrelated = self.pane(marker="other")
        other_pid = self.tmux("display-message", "-p", "-t", unrelated, "#{pane_pid}")
        self.pane()
        seam = f"""markers = probe.member_markers
def inspect(pid):
    if pid == {shell}:
        raise AssertionError('unrelated shell environment was read')
    if pid == {other_pid}:
        raise PermissionError('unrelated Codex environment is inaccessible')
    return markers(pid)
probe.member_markers = inspect
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [line])

    def test_inaccessible_target_and_conflicting_wrapper_refuse(self):
        pane = self.pane()
        native = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        seam = f"""markers = probe.member_markers
def inspect(pid):
    if pid == {native}:
        raise PermissionError('target environment is inaccessible')
    return markers(pid)
probe.member_markers = inspect
"""
        result = self.send(self.line("next"), seam=seam)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("no unique foreground", result.stdout)
        self.tmux("kill-pane", "-t", pane)

        pane = self.pane(wrapper=True)
        root = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        seam = ("markers = probe.member_markers; "
                f"probe.member_markers = lambda pid: {{'other'}} if pid == {root} else markers(pid); ")
        result = self.send(self.line("next"), seam=seam)
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("conflicting environment", result.stdout)
        self.assertEqual(self.received(), [])

    def test_pinned_lead_checks_only_its_own_pane(self):
        other = self.pane(marker="other", installed=True)
        other_pid = self.tmux("display-message", "-p", "-t", other, "#{pane_pid}")
        pane = self.pane(marker="", installed=True)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        seam = f"""inspect = probe.foreground
def foreground(pid, tty, table):
    if pid == {other_pid}:
        raise AssertionError('unrelated pane was probed')
    return inspect(pid, tty, table)
probe.foreground = foreground
"""
        line = self.line("notices", "owner")
        result = self.send(line, "--lead", who="owner", seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [line])

    def test_missing_server_pin_copy_mode_and_wrap_refuse_before_typing(self):
        pane = self.pane(width=80)
        result = self.send(self.line("next"))
        self.assertIn("wrap", result.stdout)
        self.tmux("copy-mode", "-t", pane)
        self.assertNotEqual(self.send("/clear").returncode, 0)
        self.tmux("send-keys", "-X", "-t", pane, "cancel")
        self.pin(["1", "2"])
        result = self.send("/clear")
        self.assertIn("does not match", result.stdout)
        self.assertIn(PLACEHOLDER, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])

    def test_clear_needs_menu_selection_and_a_new_blank_chat(self):
        for mode in ("no-menu", "unselected", "wrong-menu", "cursor-changed", "bad-echo",
                     "stale-clear", "low-clear", "stale-transcript", "normal"):
            with self.subTest(mode=mode):
                pane = self.pane(mode=mode)
                self.addCleanup(self.tmux, "kill-pane", "-t", pane, check=False)
                result = self.send("/clear")
                if mode in ("low-clear", "normal"):
                    self.assertEqual(result.returncode, 0, result)
                    self.assertNotIn(OLD, self.tmux("capture-pane", "-p", "-t", pane))
                else:
                    self.assertEqual(result.returncode, 5, result)
                    self.assertIn("Do not retry automatically", result.stdout)
                expected = ["/clear"] if mode in ("stale-clear", "low-clear", "stale-transcript", "normal") else []
                self.assertEqual(self.received(), expected)
                if self.log.exists():
                    self.log.unlink()
                self.tmux("kill-pane", "-t", pane)

    def test_missing_percentage_is_allowed_only_for_the_pinned_lead(self):
        footer = "  gpt-0.1-sample high"
        pane = self.pane(marker="", footer=footer)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        for line in (self.line("notices", "owner"), "/compact"):
            result = self.send(line, "--lead", who="owner")
            self.assertEqual(result.returncode, 0, result)
        expected = [self.line("notices", "owner"), "/compact"]
        self.assertEqual(self.received(), expected)
        self.pane(marker="worker", footer=footer)
        result = self.send(self.line("next"))
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual(self.send("/compact", "--lead", who="worker").returncode, 4)
        self.assertEqual(self.received(), expected)

    def test_compact_only_to_pinned_lead_with_selected_menu(self):
        pane = self.pane(marker="", mode="unselected")
        self.assertEqual(self.send("/compact", "--lead", who="owner").returncode, 4)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        self.assertEqual(self.send("/clear", "--lead", who="owner").returncode, 6)
        result = self.send("/compact", "--lead", who="owner")
        self.assertEqual(result.returncode, 5, result)
        self.assertEqual(self.received(), [])
        pane = self.pane(marker="other")
        self.cfg["meta"]["lead_panes"]["owner"] = pane
        self.configure()
        self.assertEqual(self.send("/compact", "--lead", who="owner").returncode, 4)
        pane = self.pane(marker="")
        self.cfg["meta"]["lead_panes"]["owner"] = pane
        self.configure()
        result = self.send("/compact", "--lead", who="owner")
        self.assertEqual(result.returncode, 0, result)
        until = time.monotonic() + 3
        while not self.received():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.02)
        self.assertEqual(self.received(), ["/compact"])

    def test_installed_footer_delivers_next_and_verifies_clear_through_wrapper(self):
        pane = self.pane(above=HISTORICAL_WORK, installed=True, wrapper=True)
        for line in (self.line("next"), "/clear"):
            result = self.send(line)
            self.assertEqual(result.returncode, 0, result)
        screen = self.tmux("capture-pane", "-p", "-t", pane)
        self.assertNotIn(HISTORICAL_WORK, screen)
        self.assertIn(INSTALLED_HEADER.strip(), screen)
        self.assertIn("Context 100% left", screen)
        self.assertEqual(self.received(), [self.line("next"), "/clear"])

    def test_only_the_pinned_lead_receives_exact_fixed_notices(self):
        pane = self.pane(marker="", installed=True)
        line = self.line("notices", "owner")
        self.assertEqual(self.send(line, "--lead", who="owner").returncode, 4)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        for bad in (self.line("notices"), self.line("next", "owner"), line + " --json", "notices"):
            with self.subTest(bad=bad):
                self.assertEqual(self.send(bad, "--lead", who="owner").returncode, 6)
        self.assertEqual(self.send(self.line("notices")).returncode, 6)
        result = self.send(line + "\n", "--lead", who="owner")
        self.assertEqual(result.returncode, 0, result)
        until = time.monotonic() + 3
        while not self.received():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.02)
        self.assertEqual(self.received(), [line])

    def test_paste_burst_settles_before_enter_for_member_and_lead_lines(self):
        self.pane(mode="paste-burst", installed=True)
        member = [self.line(action) for action in ("next", "save", "stop")] + ["/clear"]
        lead = [self.line("notices", "owner"), "/compact"]
        for i, line in enumerate(member, 1):
            result = self.send(line)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(self.received(), member[:i])
        self.cfg["meta"]["lead_panes"] = {"owner": self.pane(marker="", mode="paste-burst", installed=True)}
        self.configure()
        for i, line in enumerate(lead, 1):
            result = self.send(line, "--lead", who="owner")
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(self.received(), member + lead[:i])

    def test_partial_redraw_submits_only_after_exact_save_echo(self):
        self.pane(mode="partial-redraw", installed=True)
        line = self.line("save")
        seam = f"""a._LIMIT = 9
snapshot = a.Delivery.capture
def capture(self, target, *, selection_y=None):
    shown = snapshot(self, target, selection_y=selection_y)
    if self.attempted and selection_y is None and shown.rows[shown.y] == {("› " + line[:-1])!r}:
        Path(self.folder, "finish-redraw").touch()
    return shown
a.Delivery.capture = capture
"""
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue((self.path / "finish-redraw").exists())
        self.assertFalse((self.path / "end-events").exists())
        self.assertEqual((self.path / "paste-events").read_text().splitlines(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])
        self.assertEqual(self.received(), [line])

    def test_lead_notices_submits_once_after_full_echo_gets_its_cursor(self):
        pane = self.pane(marker="", mode="cursor-redraw", installed=True, width=190)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        line = self.line("notices", "owner")
        seam = f"""snapshot = a.Delivery.capture
def capture(self, target, *, selection_y=None):
    shown = snapshot(self, target, selection_y=selection_y)
    if self.attempted and selection_y is None and shown.x == 2 and shown.rows[shown.y] == {('› ' + line)!r}:
        Path(self.folder, 'finish-redraw').touch()
    return shown
a.Delivery.capture = capture
"""
        result = self.send(line, "--lead", who="owner", seam=seam)
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue((self.path / "finish-redraw").exists())
        self.assertFalse((self.path / "end-events").exists())
        for event in ("paste-events", "enter-events"):
            self.assertEqual((self.path / event).read_text().splitlines(), [line])
        self.assertEqual(self.received(), [line])

    def test_lasting_partial_redraw_never_sends_end_or_enter(self):
        pane = self.pane(mode="partial-redraw", installed=True)
        line = self.line("save")
        result = self.send(line, seam="a._LIMIT = 9")
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("exact Codex echo or selected slash command could not be verified", result.stdout)
        self.assertEqual((self.path / "paste-events").read_text().splitlines(), [line])
        self.assertFalse((self.path / "end-events").exists())
        self.assertFalse((self.path / "enter-events").exists())
        self.assertEqual(self.received(), [])
        self.assertIn("› " + line[:-1] + "\n", self.tmux("capture-pane", "-p", "-t", pane))

    def test_selected_suffix_recovers_member_and_lead_lines_once(self):
        self.pane(mode="suffix", installed=True, width=190)
        lead = self.pane(marker="", mode="suffix", installed=True, width=190)
        self.cfg["meta"]["lead_panes"] = {"owner": lead}
        self.configure()
        member_line, lead_line = self.line("save"), self.line("notices", "owner")
        for line, who, args in ((member_line, "worker", ()), (lead_line, "owner", ("--lead",))):
            with self.subTest(who=who):
                result = self.send(line, *args, who=who)
                self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [member_line, lead_line])
        self.assertEqual("".join((self.path / "paste-events").read_text().splitlines()), member_line + lead_line)
        for name in ("end-events", "enter-events"):
            self.assertEqual((self.path / name).read_text().splitlines(), [member_line, lead_line])

    def test_end_requires_a_selected_exact_plain_echo(self):
        for mode, action in (("suffix-unhighlighted", "save"), ("suffix-partial", "save"), ("suffix", "clear")):
            with self.subTest(mode=mode, action=action):
                pane = self.pane(mode=mode, installed=True, width=190)
                result = self.send(self.line(action))
                self.assertEqual(result.returncode, 5, result)
                for name in ("end-events", "enter-events"):
                    self.assertFalse((self.path / name).exists(), name)
                self.tmux("kill-pane", "-t", pane)

    def test_selected_suffix_requires_unchanged_echo_at_end(self):
        line = self.line("save")
        for mode in ("suffix-changed", "suffix-layout", "suffix-footer", "suffix-stuck"):
            with self.subTest(mode=mode):
                pane = self.pane(mode=mode, installed=True, width=190)
                result = self.send(line, seam="a._LIMIT = 4")
                self.assertEqual(result.returncode, 5, result)
                events = self.path / "end-events"
                self.assertEqual(events.read_text().splitlines(), [line])
                self.assertFalse((self.path / "enter-events").exists())
                events.unlink()
                self.tmux("kill-pane", "-t", pane)

    def test_existing_selected_draft_is_left_alone(self):
        pane = self.pane(mode="suffix", width=190)
        line = self.line("save")
        self.tmux("send-keys", "-l", "-t", pane, line)
        until = time.monotonic() + 3
        while "› " + line not in self.tmux("capture-pane", "-p", "-t", pane):
            self.assertLess(time.monotonic(), until)
            time.sleep(0.03)
        result = self.send(line)
        self.assertEqual(result.returncode, 2, result)
        self.assertEqual("".join((self.path / "paste-events").read_text().splitlines()), line)
        self.assertFalse((self.path / "end-events").exists())
        self.assertFalse((self.path / "enter-events").exists())

    def test_selected_suffix_rechecks_the_pin_before_end_and_enter(self):
        line = self.line("save")
        for after_end in (False, True):
            with self.subTest(after_end=after_end):
                original = self.tmux("display-message", "-p", "#{pid} #{start_time}").split()
                pane = self.pane(mode="suffix", width=190)
                seam = f"""saved = a.Delivery.send
after_end = {after_end!r}
def change(self, target, frame, line=None, *, end=False):
    saved(self, target, frame, line, end=end)
    if (after_end and end) or (not after_end and line is not None):
        with sqlite3.connect(os.path.join(self.folder, 'eng.db')) as db:
            from store.state import value
            value(db, 'tmux', ['1', '2'])
a.Delivery.send = change
"""
                result = self.send(line, seam=seam)
                self.assertEqual(result.returncode, 5, result)
                self.assertIn("does not match", result.stdout)
                self.assertEqual((self.path / "end-events").exists(), after_end)
                self.assertFalse((self.path / "enter-events").exists())
                self.tmux("kill-pane", "-t", pane)
                self.pin(original)

    def test_selected_suffix_guards_the_frame_and_tmux_mode_before_end(self):
        changed_frame = """saved = a.Delivery.capture
def change(self, target, *, selection_y=None):
    observed = saved(self, target, selection_y=selection_y)
    if selection_y is None:
        return observed
    frame, styled = observed
    return frame._replace(rows=('another answer', *frame.rows[1:])), styled
a.Delivery.capture = change
"""
        changed_mode = """saved = a.InputLineGuard.send_if
def change(pane, line, fields, send, *, end=False):
    if end:
        send('copy-mode', '-t', pane)
    return saved(pane, line, fields, send, end=end)
a.InputLineGuard.send_if = change
"""
        for seam, message in ((changed_frame, "could not be verified before End"),
                              (changed_mode, "tmux pane changed before delivery")):
            with self.subTest(message=message):
                pane = self.pane(mode="suffix", width=190)
                result = self.send(self.line("save"), seam=seam)
                self.assertEqual(result.returncode, 5, result)
                self.assertIn(message, result.stdout)
                self.assertFalse((self.path / "end-events").exists())
                self.assertFalse((self.path / "enter-events").exists())
                self.tmux("kill-pane", "-t", pane)

    def test_lingering_draft_and_paste_newline_are_uncertain_without_retry(self):
        for mode, line in (("linger", self.line("next")), ("newline", self.line("stop")), ("newline", "/clear")):
            with self.subTest(mode=mode, line=line):
                pane = self.pane(mode=mode)
                result = self.send(line)
                self.assertEqual(result.returncode, 5, result)
                self.assertIn("Do not retry automatically", result.stdout)
                screen = self.tmux("capture-pane", "-p", "-t", pane)
                self.assertIn("› " + line, screen)
                if mode == "newline":
                    self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{cursor_x}"), "2")
                self.assertEqual(self.received(), [])
                events = self.path / "enter-events"
                self.assertEqual(events.read_text().splitlines(), [line])
                events.unlink()
                self.tmux("kill-pane", "-t", pane)

    def test_slow_submission_waits_for_the_composer_update(self):
        self.pane(mode="slow-submit", installed=True)
        line = self.line("save")
        result = self.send(line)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), [line])
        self.assertEqual((self.path / "enter-events").read_text().splitlines(), [line])

    def test_expiring_deadline_after_literal_never_sends_enter(self):
        pane = self.pane()
        seam = """saved = a.Delivery.send
def expire(self, target, frame, line=None):
    saved(self, target, frame, line)
    if line is not None:
        self.deadline = a.time.monotonic() + 0.1
a.Delivery.send = expire
"""
        line = self.line("next")
        result = self.send(line, seam=seam)
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("settle", result.stdout)
        self.assertIn("› " + line, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertFalse((self.path / "enter-events").exists())

    def test_rechecks_server_pin_after_echo(self):
        self.pane()
        seam = (
            "saved = a.Delivery.send; "
            "exec('def change(self, target, frame, line=None):\\n"
            "    saved(self, target, frame, line)\\n"
            "    if line is not None:\\n"
            "        with sqlite3.connect(os.path.join(self.folder, \\'eng.db\\')) as db:\\n"
            "            from store.state import value\\n"
            "            value(db, \\'tmux\\', [\\'1\\', \\'2\\'])'); "
            "a.Delivery.send = change; "
        )
        result = self.send("/clear", seam=seam)
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("does not match", result.stdout)
        self.assertEqual(self.received(), [])

    def test_tmux_gate_refuses_a_mode_change_at_enter(self):
        pane = self.pane()
        seam = (
            "saved = a.Delivery.send; "
            "exec('def change(self, target, frame, line=None):\\n"
            "    if line is None:\\n"
            "        self.run(*target.tmux, \\'copy-mode\\', \\'-t\\', target.pane[2])\\n"
            "    saved(self, target, frame, line)'); "
            "a.Delivery.send = change; "
        )
        result = self.send("/clear", seam=seam)
        self.assertEqual(result.returncode, 5, result)
        self.assertIn("changed before delivery", result.stdout)
        self.assertEqual(self.received(), [])
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}"), "1")

    def test_already_blank_clear_has_no_observable_new_chat(self):
        pane = self.pane(above=BANNER)
        result = self.send("/clear")
        self.assertEqual(result.returncode, 4, result)
        self.assertIn("already blank", result.stdout)
        self.assertIn(PLACEHOLDER, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])

    def test_busy_adapter_lock_prevents_typing(self):
        pane = self.pane()
        server = self.tmux("display-message", "-p", "#{pid} #{start_time}").split()
        with patch.object(adapter, "_LOCK_DIR", self.path / "locks"):
            with adapter._pane_lock(*server, pane):
                result = self.send("/clear")
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("delivery is already using this pane", result.stdout)
        self.assertIn(PLACEHOLDER, self.tmux("capture-pane", "-p", "-t", pane))
        self.assertEqual(self.received(), [])

    def test_concurrent_delivery_to_other_pane_while_clear_holds_its_lock(self):
        self.pane(mode="slow-clear")
        self.pane(marker="other")
        line = self.line("next", "other")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(self.send, "/clear", seam="a._LIMIT = 8")
            try:
                until = time.monotonic() + 4
                while not self.received():
                    self.assertFalse(pending.done(), pending)
                    self.assertLess(time.monotonic(), until)
                    time.sleep(0.02)
                self.assertEqual(self.received(), ["/clear"])

                other = self.send(line, who="other")
                self.assertEqual(other.returncode, 0, other)
                self.assertFalse(pending.done())
                same = self.send(self.line("next"))
                self.assertEqual(same.returncode, 2, same)
                self.assertIn("delivery is already using this pane", same.stdout)
                self.assertEqual(self.received(), ["/clear", line])
                self.assertFalse(pending.done())
            finally:
                (self.path / "allow-clear").touch()
            result = pending.result(timeout=9)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.received(), ["/clear", line])

    def test_same_pane_number_on_distinct_server_pins_does_not_contend(self):
        with patch.object(adapter, "_LOCK_DIR", self.path / "locks"):
            with adapter._pane_lock("101", "201", "%1"):
                with adapter._pane_lock("102", "201", "%1"):
                    with adapter._pane_lock("101", "202", "%1"):
                        pass

    def test_per_pane_lock_refuses_symbolic_links(self):
        pane = self.pane()
        locks = self.path / "locks"
        unrelated = self.path / "unrelated"
        unrelated.mkdir(mode=0o700)
        locks.symlink_to(unrelated, target_is_directory=True)
        self.assertEqual(self.send("/clear").returncode, 4)
        self.assertFalse(list(unrelated.iterdir()))

        locks.unlink()
        locks.mkdir(mode=0o700)
        server = self.tmux("display-message", "-p", "#{pid} #{start_time}").split()
        target = unrelated / "file"
        target.write_bytes(b"fixture purpose")
        target.chmod(0o600)
        (locks / "-".join((*server, pane))).symlink_to(target)
        self.assertEqual(self.send("/clear").returncode, 4)
        self.assertEqual(target.read_bytes(), b"fixture purpose")
        self.assertEqual(self.received(), [])


if __name__ == "__main__":
    unittest.main()
