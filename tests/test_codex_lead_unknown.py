"""Private frame fixtures for lead input when no context percentage is shown."""
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents.codex_input import Frame


def frame(footer="gpt-0.1-sample · ? for shortcuts", prompt="›", before=("Earlier conversation",), x=2, lead=True):
    rows = (*before, prompt, "", footer)
    return Frame(rows, len(before), x, 160, 30, lead)


class CodexLeadUnknown(unittest.TestCase):
    def test_lead_accepts_only_the_named_model_and_shortcut_footer(self):
        footer = frame().idle()
        self.assertIsNotNone(footer)
        self.assertIsNone(footer.context_left)
        self.assertFalse(frame().fresh())

    def test_clear_proof_requires_a_blank_view_and_not_a_percentage(self):
        header = ("generic startup banner",)
        with patch("agents.codex_startup._BANNER", re.compile("generic startup banner")):
            fresh = frame(footer="gpt-0.1-sample · Context 100% left · ? for shortcuts",
                          prompt="› Ask Codex to do anything", before=header)
            self.assertTrue(fresh.fresh())
            self.assertTrue(frame(prompt="› Ask Codex to do anything", before=header).fresh())
            self.assertFalse(frame(prompt="› Ask Codex to do anything", before=(*header, "Earlier reply")).fresh())

    def test_lead_flag_not_process_arguments_controls_missing_context(self):
        with patch.object(sys, "argv", ["other.py", "--lead"]):
            for lead in (False, 1, "yes"):
                with self.subTest(lead=lead):
                    self.assertIsNone(frame(lead=lead).idle())
        with patch.object(sys, "argv", ["other.py"]):
            self.assertIsNotNone(frame(lead=True).idle())

    def test_ambiguous_footer_draft_and_dialog_are_refused(self):
        for footer in ("? for shortcuts", "gpt-0.1-sample", "gpt-0.1-sample · extra · ? for shortcuts",
                       "gpt-0.1-sample · ? for shortcuts · ? for shortcuts",
                       "gpt-0.1-sample · ← for agents · ? for shortcuts"):
            with self.subTest(footer=footer):
                self.assertIsNone(frame(footer=footer).idle())
        self.assertIsNone(frame(prompt="› draft", x=7).idle())
        self.assertIsNone(frame(before=("press enter to confirm or esc to cancel",)).idle())

    def test_lead_action_allowlist_does_not_include_clear(self):
        from cli.codex_input import fixed_line, Refused
        with self.assertRaises(Refused):
            fixed_line("/clear", "/tmp/team", "lead", True)
        self.assertEqual(fixed_line("/compact", "/tmp/team", "lead", True), "/compact")

    def test_capture_passes_the_verified_lead_flag(self):
        from cli.codex_input import Delivery
        from types import SimpleNamespace
        pane = ("1", "2", "%1", "3", "tty", "0", "0", "1", "client")
        target = SimpleNamespace(pane=pane, tmux=("tmux",))
        output = "\t".join((*pane, "1", "2", "160", "30")) + "\nEarlier conversation\n›\n\ngpt-0.1-sample · ? for shortcuts"
        for lead in (True, False):
            with self.subTest(lead=lead):
                delivery = Delivery("/tmp/team", "lead", lead, None, 10**12)
                with patch.object(delivery, "run", return_value=output):
                    observed = delivery.capture(target)
                self.assertEqual(observed.lead, lead)
                self.assertEqual(bool(observed.idle()), lead)

    def test_delivery_rechecks_exact_echo_and_submission(self):
        from cli.codex_input import Delivery, Refused
        from domain.values import ActionKind, FixedLine
        line = FixedLine(ActionKind.COMPACT, "lead")
        idle = frame()
        rows = ("Earlier conversation", "› /compact  Compact description", "", "› /compact", "", "gpt-0.1-sample")
        echoed = Frame(rows, 3, 10, 160, 30, True)
        delivery = Delivery("/tmp/team", "lead", True, None, 10**12)
        with patch("cli.codex_input.time.sleep"), patch.object(delivery, "capture", side_effect=[idle, idle, echoed, echoed, idle]), \
                patch.object(delivery, "recheck") as recheck, patch.object(delivery, "send") as send, \
                patch.object(delivery, "verify_submission", wraps=delivery.verify_submission) as verify:
            delivery.deliver(line, "target")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(recheck.call_count, 2)
            verify.assert_called_once_with("target", clearing=False)
        bad = frame(footer="gpt-0.2-sample", prompt="› /compact", x=10)
        with patch("cli.codex_input.time.sleep"), patch.object(delivery, "capture", side_effect=[idle, idle, bad]), \
                patch.object(delivery, "recheck"), patch.object(delivery, "send") as send:
            with self.assertRaises(Refused):
                delivery.deliver(line, "target")
            self.assertEqual(send.call_count, 1)
        with patch("cli.codex_input.time.sleep"), patch("cli.codex_input._SUBMISSION_WAIT", 0.01), \
                patch.object(delivery, "capture", side_effect=[idle, idle, echoed, echoed]), \
                patch.object(delivery, "recheck"), patch.object(delivery, "send") as send:
            with self.assertRaisesRegex(Refused, "did not show an empty composer"):
                delivery.deliver(line, "target")
            self.assertEqual(send.call_count, 2)

    def test_echo_requires_the_same_model_and_exact_line(self):
        before = frame()
        line = "Run: example"
        echoed = frame(footer="gpt-0.1-sample", prompt="› " + line, x=2 + len(line))
        self.assertTrue(echoed.echo(before, line, 2 + len(line)))
        self.assertFalse(frame(footer="gpt-0.2-sample", prompt="› " + line,
                               x=2 + len(line)).echo(before, line, 2 + len(line)))
        self.assertFalse(echoed.echo(before, "other", 2 + len(line)))
        self.assertFalse(frame(footer="gpt-0.1-sample", prompt="› " + line, x=2 + len(line),
                               lead=False).echo(before, line, 2 + len(line)))


if __name__ == "__main__":
    unittest.main()
