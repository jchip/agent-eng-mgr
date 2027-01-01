"""Input delivery through terminal adapters: a made-up backend, a private tmux server and a private Zellij session."""
import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import claude_input, terminal_input
from agents.agy_delivery import Capture, dismiss_survey
from domain.values import ActionKind, FixedLine
from private_tmux import PrivateTmux as TmuxServer
from test_agy_context import FIXTURE
import type_line
import window

RULE = "─" * 80
FOOTER = "? for shortcuts    Example Model · medium"
SURVEY = "How is the CLI experience so far? [1] Good [2] Fine [3] Bad [0] Skip"
COMPACT = FixedLine(ActionKind.COMPACT, "lead")


def frame(draft="", footer=FOOTER):
    return f"old conversation\n{RULE}\n> {draft}\n{RULE}\n{footer}"


def ambient(*args):
    raise AssertionError("reached the ambient tmux")


class Backend:
    """A terminal that knows no pane mode and refuses any expected field it cannot prove."""
    def __init__(self, command="agy"):
        self.row = dict(pid="12", start_time="34", pane_id="%7", pane_pid="56", session_id="$12", window_id="@1",
                        cursor_y="2", cursor_x="2", pane_width="80", pane_in_mode="", pane_dead="0",
                        pane_current_command=command)
        self.screen, self.sent, self.typed = frame(), [], lambda line: None

    def server(self):
        return ["12", "34"]

    def panes(self):
        return [dict(self.row, pane_id="%8", pane_pid="99"), dict(self.row)]

    def capture(self, pane, styled=False):
        return self.screen

    def send(self, pane, key, fields):
        if pane != "%7" or not fields or not all(v and self.row.get(k) == v for k, v in fields.items()):
            return False
        self.sent.append((key, fields))
        if type(key) is FixedLine:
            self.typed(key)
        elif key == "0":
            self.screen = frame()
        return True


class Fake(unittest.TestCase):
    cfg = {"meta": {"terminal": {"adapter": "zellij", "session": "sample"}}}

    def setUp(self):
        self.backend = Backend()
        for target, value in (("agents.terminal.backend", lambda cfg: self.backend), ("window.tmux", ambient),
                              ("window.server", ambient), ("type_line.check_lead", lambda *a: None),
                              ("type_line.server_pin", lambda: ["12", "34"])):
            guard = patch(target, value)
            guard.start()
            self.addCleanup(guard.stop)

    def deliver(self, text=COMPACT):
        args = SimpleNamespace(lead=True, who="lead", prompt=">")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                type_line.deliver_agy(args, self.cfg, {}, "%7", text)
            except SystemExit as stop:
                return stop.code, output.getvalue()
        return 0, output.getvalue()

    def keys(self):
        return [key for key, _ in self.backend.sent]

    def test_one_enter_follows_the_text_even_when_it_is_never_drawn(self):
        self.assertEqual(self.deliver(), (0, ""))
        self.assertEqual(self.keys(), [COMPACT, None])
        first, last = (fields for _, fields in self.backend.sent)
        self.assertNotIn("pane_in_mode", first)
        self.assertEqual(first.keys() - last.keys(), {"cursor_x", "cursor_y"})

    def test_another_server_or_an_unproved_value_gets_nothing(self):
        with patch("type_line.server_pin", return_value=["12", "35"]):
            self.assertEqual(self.deliver()[0], 2)
        for field in ("pane_pid", "cursor_x", "pane_current_command"):
            with self.subTest(field=field), patch.dict(self.backend.row, {field: ""}), self.assertRaises(ValueError):
                self.deliver()
        self.assertEqual(self.backend.sent, [])

    def test_an_approval_after_typing_gets_no_enter(self):
        self.backend.typed = lambda line: setattr(self.backend, "screen", frame(line, FOOTER + "\nRun this command?"))
        self.assertEqual(self.deliver()[0], 2)
        self.assertEqual(self.keys(), [COMPACT])

    def test_bound_agy_identity_is_rechecked_before_typing_and_enter(self):
        args = SimpleNamespace(lead=False, who="member", prompt=">")
        bound = [56, [1, 2], "first"]
        with tempfile.TemporaryDirectory() as folder, patch("type_line.eng.folder", return_value=folder), \
                patch("type_line.loop.agy_ready", return_value=True), patch("type_line.settle"), \
                patch("agents.agy_snapshot.identity") as identity:
            line = FixedLine(ActionKind.NEXT, args.who, program=str(Path(folder, "eng.py")), folder=folder)
            for readings, keys in (([KeyError("conversation_id")], []), ([bound, [56, [3, 4], "first"]], []),
                                   ([bound, bound, [56, [1, 2], "second"]], [line])):
                identity.side_effect = readings
                with self.assertRaisesRegex(ValueError, "bound agy"):
                    type_line.deliver_agy(args, self.cfg, dict(send=["guarded"]), "%7", line, bound=bound)
                self.assertEqual(self.keys(), keys)

    def test_a_running_timer_is_read_from_the_same_terminal(self):
        self.backend.screen = frame() + "\n  30m timer running"
        with patch("loop.asked", return_value={"state": "idle"}), \
                contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            type_line.check_state(self.cfg, {"state": ["sample"]}, "%7", "/clear", "lead")
        self.assertIn("timer running", output.getvalue())

    def test_the_survey_key_uses_the_adapter(self):
        self.backend.screen = frame(footer=FOOTER + "\n" + SURVEY)
        term = terminal_input.driver(self.cfg, ambient)
        read = lambda: Capture.read(ambient, self.cfg, "%7", ["12", "34"])
        dismiss_survey(read(), read, lambda: None, lambda key, fields: term.send("%7", key, fields))
        self.assertEqual(self.keys(), ["0"])

    def test_a_pane_that_changes_during_the_capture_gives_no_reading(self):
        def capture(pane, styled=False):
            self.backend.row["cursor_x"] = str(int(self.backend.row["cursor_x"]) + 1)
            return frame()
        self.backend.capture = capture
        with self.assertRaises(ValueError):
            Capture.read(ambient, self.cfg, "%7", ["12", "34"])

    def test_claude_transcript_is_restored_through_the_adapter(self):
        self.backend = Backend("claude")
        footer = "  Showing detailed transcript · ctrl+o to toggle"
        self.backend.screen = "old reply\n" + footer
        self.backend.row.update(cursor_y="1")
        send = self.backend.send

        def toggle(pane, key, fields):
            sent = send(pane, key, fields)
            if sent:
                self.backend.screen = f"{RULE}\n❯ \n{RULE}"
            return sent
        self.backend.send = toggle
        registered = {"pid": 56, "sessionId": "one", "status": "idle", "statusUpdatedAt": 5000}
        facts = SimpleNamespace(team=lambda: "team", server=lambda cfg: ["12", "34"], seats=lambda cfg: None,
                                registration=lambda pane, seats: registered, started=lambda pid: 1,
                                composer=lambda cfg, pane: None if footer in self.backend.screen else "")
        seen = {"state": "idle", "session": "one", "since": 5}
        with patch("agents.claude_input._foreground", return_value=True):
            recheck = claude_input.restore(facts, ambient, self.cfg, "%7", seen, lambda: ["12", "34"], lambda: True)
            self.assertTrue(recheck and recheck())
        self.assertEqual(self.keys(), ["C-o"])
        self.assertNotIn("pane_in_mode", self.backend.sent[0][1])


class Selection(unittest.TestCase):
    def test_only_the_legacy_setting_uses_the_command_runner(self):
        calls = []
        run = lambda cfg, *words: calls.append(words) or "12 34\n"
        self.assertEqual(terminal_input.driver({"meta": {"tmux": "sample"}}, run).server(), ["12", "34"])
        self.assertEqual(len(calls), 1)
        explicit = {"meta": {"terminal": {"adapter": "tmux", "socket": "sample"}}}
        with patch("agents.tmux.subprocess.run", side_effect=OSError) as native:
            self.assertIsNone(terminal_input.driver(explicit, run).server())
        self.assertEqual(native.call_args[0][0][:4], ["tmux", "-N", "-L", "sample"])
        self.assertEqual(len(calls), 1)


@unittest.skipUnless(shutil.which("tmux"), "requires tmux")
class PrivateTmux(unittest.TestCase):
    def test_explicit_socket_reads_and_types_without_the_runner(self):
        with TmuxServer() as server:
            server.run("new-session", "-d", "-x", "90", "-y", "20", "cat")
            term = terminal_input.driver({"meta": {"terminal": {"adapter": "tmux", "socket": server.socket}}}, ambient)
            pane = server.run("display-message", "-p", "#{pane_id}").strip()
            (pid, mode), _ = term.snapshot(pane, ("pid", "pane_in_mode"))
            self.assertEqual(mode, "0")
            self.assertFalse(term.send(pane, COMPACT, [("pid", pid + "0")]))
            self.assertTrue(term.send(pane, COMPACT, [("pid", pid), ("pane_in_mode", "0")]))
            self.assertTrue(term.send(pane, None, {"pid": pid}))
            until = time.monotonic() + 5
            while term.capture(pane).split("\n")[:2] != ["/compact", "/compact"]:
                self.assertLess(time.monotonic(), until)
                time.sleep(.05)


@unittest.skipUnless(shutil.which("zellij") and shutil.which("cc"), "requires zellij and cc")
class PrivateZellij(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.folder, self.name = temp.name, "test-" + uuid.uuid4().hex[:12]
        self.binary = str(Path(temp.name, "agy"))
        subprocess.run([shutil.which("cc"), "-x", "c", "-", "-o", self.binary], input=FIXTURE, text=True,
                       check=True, capture_output=True, timeout=30)
        env = dict(PATH=os.environ["PATH"], HOME=temp.name, XDG_RUNTIME_DIR=temp.name,
                   ZELLIJ_SOCKET_DIR=temp.name, SHELL="/bin/sh", TERM="xterm-256color",
                   ZELLIJ_CONFIG_FILE=str(Path(temp.name, "config.kdl")))
        Path(temp.name, "config.kdl").write_text('show_startup_tips false\ndefault_layout "compact"\n')
        isolated = patch.dict(os.environ, env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.cli("attach", "--create-background", self.name)
        self.addCleanup(self.cli, "kill-session", self.name)

    def cli(self, *args):
        result = subprocess.run(["zellij", *args], capture_output=True, text=True, timeout=8, cwd=self.folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def until(self, ready):
        end = time.monotonic() + 15
        while not ready():
            self.assertLess(time.monotonic(), end)
            time.sleep(.1)

    def test_a_fixed_line_and_one_enter_reach_the_pane(self):
        rule = "─" * 50
        start = f"\033[2J\033[Hold conversation\r\n{rule}\r\n> "
        end = f"\r\n{rule}\r\n{FOOTER}\033[2A\r\033[2C"
        got = Path(self.folder, "got")
        cfg = {"meta": {"terminal": {"adapter": "zellij", "session": self.name}}}
        term = terminal_input.driver(cfg)
        self.until(term.server)
        # The first pane closes below. The program draws only after its pane has the full width.
        target = self.cli("--session", self.name, "action", "new-pane", "--", "/bin/sh", "-c", 'sleep 2; exec "$@"',
                          "sh", self.binary, str(got), start + end, start, end, start + end, start + end).strip()
        self.cli("--session", self.name, "action", "close-pane", "--pane-id", "terminal_0")
        pane = "%" + target.split("_")[1]
        def composed():
            try:                # The footer is drawn before the cursor reaches the composer.
                return Capture.read(ambient, cfg, pane, term.server()).idle()
            except ValueError:
                return False
        self.until(composed)
        args = SimpleNamespace(lead=True, who="lead", prompt=">")
        with patch("window.tmux", ambient), patch("window.server", ambient), patch("type_line.check_lead"), \
                patch("type_line.server_pin", return_value=term.server()):
            type_line.deliver_agy(args, cfg, {}, pane, COMPACT)
        self.until(got.exists)
        self.assertEqual(got.read_text(), "/compact\n")


if __name__ == "__main__":
    unittest.main()
