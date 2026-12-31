"""Fixed lines and slash commands for members and the pinned lead."""
import sqlite3
import time
import unittest

from test_codex_input import DeliveryCase, ENG, HISTORICAL_WORK, INSTALLED_HEADER
from domain.values import FixedLine
from store import state


class Commands(DeliveryCase):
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

    def managed_member(self):
        self.cfg["members"]["worker"].update(agent="codex", manage_context=True, send=["send"], answer_send=["answer"])
        self.configure()

    def test_only_managed_member_gets_exact_compact_once(self):
        self.pane(mode="paste-burst")
        self.managed_member()
        for value in (False, 1, "true"):
            self.cfg["members"]["worker"]["manage_context"] = value
            self.configure()
            self.assertNotEqual(self.send("/compact").returncode, 0)
        self.managed_member()
        for bad in (" /compact", "/compact ", "/compact extra", "/compact\n/clear", "/compact\n\n"):
            self.assertEqual(self.send(bad).returncode, 6)
        self.cfg["members"]["other"].update(agent="codex", manage_context=True, send=["send"], answer_send=["answer"])
        self.configure()
        self.assertEqual(self.send("/compact", who="other").returncode, 4)
        self.assertFalse((self.path / "paste-events").exists())
        self.enters_once(self.send("/compact\n"), "/compact")
        self.assertEqual(self.received(), ["/compact"])

    def test_managed_member_compact_rechecks_composer_and_pin(self):
        self.managed_member()
        for active in ("• Working (3s • esc to interrupt)", "Press enter to confirm or esc to cancel"):
            pane = self.pane(above=active)
            self.assertEqual(self.send("/compact").returncode, 2)
            self.assertFalse((self.path / "paste-events").exists())
            self.tmux("kill-pane", "-t", pane)
        pane = self.pane()
        self.tmux("send-keys", "-l", "-t", pane, "draft")
        self.assertEqual(self.send("/compact").returncode, 2)
        self.assertFalse((self.path / "enter-events").exists())
        self.tmux("kill-pane", "-t", pane)
        (self.path / "paste-events").unlink()
        self.pane(mode="dialog")
        self.refuses_enter(self.send("/compact"), "/compact", "approval dialog is open")
        with sqlite3.connect(self.path / "eng.db") as db:
            state.discard(db, state.SERVER_PIN)
        self.assertEqual(self.send("/compact").returncode, 4)
        self.assertEqual(self.received(), [])

    def test_revoked_management_stops_member_compact_before_enter(self):
        self.managed_member()
        self.pane()
        seam = """
import json
original = a.Delivery.send
def revoke(self, target, frame=None, line=None):
    original(self, target, frame, line)
    path = Path(self.folder, 'team.json')
    cfg = json.loads(path.read_text())
    cfg['members'][self.who]['manage_context'] = False
    path.write_text(json.dumps(cfg))
a.Delivery.send = revoke
"""
        self.refuses_enter(self.send("/compact", seam=seam), "/compact", "team placement or process changed")

    def test_compact_only_to_pinned_lead(self):
        pane = self.pane(marker="")
        self.assertEqual(self.send("/compact", "--lead", who="owner").returncode, 4)
        self.cfg["meta"]["lead_panes"] = {"owner": pane}
        self.configure()
        self.assertEqual(self.send("/clear", "--lead", who="owner").returncode, 6)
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


if __name__ == "__main__":
    unittest.main()
