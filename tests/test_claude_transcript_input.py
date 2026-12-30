"""Claude transcript recovery uses synthetic sessions and private tmux servers."""
from pathlib import Path
from unittest.mock import patch

from test_eng import eng
from test_window import Windows
from agents import claude_socket
import lead_wake
import loop
import window


class TranscriptInput(Windows):
    def launch(self, detail, *, socket=False):
        opts = ("-e", f"SOCKET={self.dir}/msg/member.sock") if socket else ()
        pane = self.window("ada", "-e", f"DETAIL={detail}", *opts)
        self.settings(lambda cfg: cfg["members"]["ada"].update(pane=pane))

    def events(self, suffix):
        path = Path(self.dir, f"ada.{suffix}")
        return path.read_text().splitlines() if path.exists() else []

    def due(self):
        self.add(only=["ada"])
        self.live()

    def test_exact_transcript_restores_and_delivers_the_fixed_line(self):
        self.launch("active")
        self.due()
        told = self.round(130)
        self.assertEqual(self.got(), [self.line("next")])
        self.assertEqual(self.events("toggles"), ["toggle"])
        self.assertFalse(any("can't type" in line for line in told))
        self.round()
        self.assertEqual(self.events("toggles"), ["toggle"])

    def test_exact_transcript_keeps_the_original_socket_route(self):
        self.launch("active", socket=True)
        self.due()
        told = self.round(130)
        line = self.line("next")
        expected = claude_socket.named(line, eng.team()["meta"]["project"])
        self.assertEqual(self.events("socket"), expected.splitlines())
        self.assertEqual(self.events("toggles"), ["toggle"])
        self.assertEqual(self.events("got"), [])
        self.assertFalse(any("can't type" in line for line in told))

    def test_unproved_transcript_frames_never_toggle_or_deliver(self):
        self.due()
        for detail in ("near", "history", "cursor", "approval", "interrupt", "draft"):
            with self.subTest(detail=detail):
                self.launch(detail)
                self.round(130)
                self.assertEqual((self.events("toggles"), self.events("got")), ([], []))

    def test_busy_session_wrong_pin_and_copy_mode_do_not_toggle(self):
        self.launch("active")
        self.due()
        with eng.data() as db:
            saved = loop.value(db, "tmux")
            loop.value(db, "tmux", ["0", "0"])
        self.round(130)
        self.assertEqual((self.events("toggles"), self.events("got")), ([], []))
        with eng.data() as db:
            loop.value(db, "tmux", saved)
        self.tmux("copy-mode", "-t", self.pane())
        self.round(130)
        self.assertEqual((self.events("toggles"), self.events("got")), ([], []))
        self.how("busy")
        self.launch("active")
        self.round(130)
        self.assertEqual((self.events("toggles"), self.events("got")), ([], []))

    def assert_blocked_after_toggle(self, detail):
        self.due()
        self.launch(detail)
        with patch.object(lead_wake, "deliver_line", wraps=lead_wake.deliver_line) as send:
            self.round(130)
        send.assert_not_called()
        self.assertEqual((self.events("toggles"), self.events("got")), (["toggle"], []))

    def test_restored_composer_must_be_empty(self):
        self.assert_blocked_after_toggle("draft-after")

    def test_session_change_during_restore_blocks_the_line(self):
        self.assert_blocked_after_toggle("session-after")

    def test_persistent_transcript_does_not_toggle_again_for_the_pending_command(self):
        self.assert_blocked_after_toggle("persistent")
        self.round(130)
        self.assertEqual((self.events("toggles"), self.events("got")), (["toggle"], []))

    def test_no_pending_command_and_no_foreground_session_do_not_toggle(self):
        self.launch("active")
        self.live()
        self.round(130)
        self.assertEqual(self.events("toggles"), [])
        self.add(only=["ada"])
        with patch("agents.claude_input._foreground", return_value=False):
            self.round(130)
        self.assertEqual((self.events("toggles"), self.events("got")), ([], []))

    def test_changed_pane_mode_at_the_toggle_is_refused(self):
        self.launch("active")
        self.due()
        real = window.tmux
        sent = []

        def race(cfg, *args):
            if args[0] == "if-shell" and " C-o;" in args[-2]:
                self.tmux("copy-mode", "-t", self.pane())
                result = real(cfg, *args)
                sent.append((result or "").strip())
                return result
            return real(cfg, *args)

        with patch.object(window, "tmux", race):
            self.round(130)
        self.assertEqual(sent, ["refused"])
        self.assertEqual((self.events("toggles"), self.events("got")), ([], []))

    def test_pane_moved_to_another_window_after_the_toggle_blocks_the_line(self):
        self.launch("active")
        other = self.window("other")
        self.due()
        real = window.tmux
        moved = []

        def race(cfg, *args):
            result = real(cfg, *args)
            if args[0] == "if-shell" and " C-o;" in args[-2] and (result or "").strip() == "sent":
                target = self.pane()
                before = self.tmux("display-message", "-p", "-t", target, "#{window_id}")
                self.tmux("swap-pane", "-d", "-s", target, "-t", other)
                moved.append(self.tmux("display-message", "-p", "-t", target, "#{window_id}") != before)
            return result

        with patch.object(window, "tmux", race), patch.object(lead_wake, "deliver_line", wraps=lead_wake.deliver_line) as send:
            self.round(130)
        send.assert_not_called()
        self.assertEqual(moved, [True])
        self.assertEqual((self.events("toggles"), self.events("got")), (["toggle"], []))
