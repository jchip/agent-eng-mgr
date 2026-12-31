"""Enter across composer redraws, paste bursts and approval dialogs."""
import unittest

from test_codex_input import DeliveryCase


class Enter(DeliveryCase):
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

    def test_enter_comes_once_whatever_the_composer_shows(self):
        """No text, cursor, menu, transcript or footer after typing can hold Enter back."""
        for mode in ("bad-echo", "partial", "hidden", "selected", "cursor-changed", "changed", "no-menu", "unselected", "wrong-menu"):
            for lead, lines in ((False, (self.line("next"), "/clear")), (True, (self.line("notices", "owner"), "/compact"))):
                pane = self.pane(marker="" if lead else "worker", mode=mode, installed=True, width=190)
                self.cfg["meta"]["lead_panes"] = {"owner": pane} if lead else {}
                self.configure()
                for line in lines:
                    if mode.endswith("menu") and not line.startswith("/"):
                        continue
                    with self.subTest(mode=mode, line=line):
                        result = self.send(line, *(["--lead"] if lead else []), who="owner" if lead else "worker")
                        self.enters_once(result, line)
                        self.assertEqual(self.received(), [line])
                        for name in (self.log, self.path / "paste-events", self.path / "enter-events"):
                            name.unlink()
                self.tmux("kill-pane", "-t", pane)

    def test_an_approval_dialog_after_typing_never_gets_enter(self):
        for mode in ("dialog", "dialog-without-hint"):
            for line in (self.line("next"), "/clear"):
                with self.subTest(mode=mode, line=line):
                    pane = self.pane(mode=mode)
                    self.refuses_enter(self.send(line), line, "approval dialog is open")
                    self.assertEqual(self.received(), [])
                    self.tmux("kill-pane", "-t", pane)
                    (self.path / "paste-events").unlink()


if __name__ == "__main__":
    unittest.main()
