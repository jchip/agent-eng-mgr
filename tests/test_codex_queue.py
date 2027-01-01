"""Exercise fixed native delivery and guarded fallback with synthetic Codex frames."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import codex_input, codex_layout, codex_queue, terminal_codex
from cli import codex_input as cli
from domain.values import ActionKind, FixedLine, NO_ENTER


THREAD = "01901234-5678-7abc-8def-0123456789ab"
OTHER = "01901234-5678-7abc-8def-0123456789ac"
QUEUED = "01901234-5678-7abc-8def-0123456789ad"
STATUS = b'tui.status_line=["model-with-reasoning","context-remaining","thread-id","status"]'
HELP = "Usage: codex queue [OPTIONS] --thread <THREAD> --message <TEXT>\n\nOptions:\n  --thread <THREAD>\n  --message <TEXT>\n"
FOOTER = "gpt-0.1-sample · Context 20% left"
LAYOUT = codex_layout.Layout(("model", "context", "thread", "state"))
WELCOME = (">_ OpenAI Codex (v0.1.0)", "~/example", "", "Local  ⌃x b cycle")


def frame(footer=f"{FOOTER} · {THREAD} · Ready", *, history=("• Prior answer",), draft="", lead=False,
          status=True):
    rows = (*history, "", "› " + draft if draft else "›", "", "  " + footer)
    if not status:
        rows += ("  ? for shortcuts",)
    return codex_input.Frame(rows, len(history) + 1, 2, 240, 24, lead, LAYOUT if status else None)


def refused(reason, code=2):
    """A refusal before Enter. Its last line lets AEM send the line again."""
    return code, f"{reason}\n{NO_ENTER}"


class QueueDelivery(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.folder = workspace.name
        self.binary = str(Path(self.folder, "codex"))
        Path(self.binary).touch()
        self.delivery = cli.Delivery(self.folder, "member", False, None, time.monotonic() + 10)
        self.target = cli.Target(terminal_codex.TmuxCodex("", lambda *args: self.delivery.run(*args)),
                                 (), ("10", "20", "%1"), ((30, "born"), (31, "born")))
        self.delivery.env = {"HOME": "/sample"}
        self.delivery.resolve = Mock(return_value=self.target)
        self.delivery.capture = Mock(return_value=frame())
        self.delivery.send = Mock(side_effect=cli.Refused("guarded composer fallback", 2))
        self.delivery.run = Mock(side_effect=(HELP, f"Queued message {QUEUED} for thread {THREAD}.\n"))
        for module, name, value in ((codex_input, "_executable", self.binary),
                                    (codex_layout, "_invocation", ([b"codex", b"-c", STATUS], [b"HOME=/sample"]))):
            hook = patch.object(module, name, return_value=value)
            setattr(self, name, hook.start())
            self.addCleanup(hook.stop)

    def invoke(self, action, *, lead=False, raw=None, locked=True):
        who = "lead" if lead else "member"
        self.delivery.who, self.delivery.lead = who, lead
        line = FixedLine(action, who, program=cli._PROGRAM, folder=self.folder) if raw is None else raw
        args = ["codex_input.py", "--dir", self.folder, "--from", who]
        if lead:
            args.append("--lead")

        @contextmanager
        def hold(*pin):
            self.locked = True
            try:
                yield
            finally:
                self.locked = False

        with patch.object(sys, "argv", args), patch.object(cli, "_stdin", return_value=str(line)), \
                patch.object(cli, "Delivery", return_value=self.delivery), redirect_stdout(io.StringIO()) as output, \
                redirect_stderr(io.StringIO()) as errors, \
                patch.object(cli, "_pane_lock", side_effect=hold) as lock:
            code = cli.main()
        self.stderr = errors.getvalue()
        if locked:
            lock.assert_called_once_with("10", "20", "%1")
        else:
            lock.assert_not_called()
        return code, output.getvalue().strip(), line

    def test_enqueues_exact_member_line_in_the_verified_thread(self):
        sample = frame(f"{FOOTER.replace('20%', '100%')} · {THREAD} · Ready", history=(*WELCOME, "• Prior answer"),
                       draft="Ask Codex to do anything")._replace(native_placeholder=True)
        events = []

        def capture(target):
            events.append("capture")
            self.assertEqual(target, self.target)
            return sample

        def resolve(expected=None):
            events.append("resolve")
            if expected is not None:
                self.assertEqual(expected, self.target)
            return self.target

        def run(*argv, **kwargs):
            events.append("help" if argv[-1] == "--help" else "enqueue")
            self.assertTrue(self.locked)
            if argv[-1] == "--help":
                self.assertFalse(self.delivery.attempted)
                return HELP
            self.assertTrue(self.delivery.attempted)
            return f"Queued message {QUEUED} for thread {THREAD}.\n"

        self.delivery.capture.side_effect = capture
        self.delivery.resolve.side_effect = resolve
        self.delivery.run.side_effect = run
        code, output, line = self.invoke(ActionKind.SAVE)
        self.assertEqual((code, output), (0, "queued"))
        self.assertEqual(events, ["resolve", "capture", "help", "resolve", "capture", "enqueue"])
        self.assertEqual(self.delivery.run.call_args_list, [
            call(self.binary, "queue", "--help", limit=0.6),
            call(self.binary, "queue", "--thread", THREAD, "--message", str(line)),
        ])
        self.delivery.send.assert_not_called()

    def test_verified_welcome_uses_the_guarded_path_without_probing_queue(self):
        for footer, lead in ((f"{FOOTER} · {THREAD} · Ready", False), (f"gpt-0.1-sample · {THREAD} · Ready", True)):
            with self.subTest(footer=footer, lead=lead):
                idle = frame(footer, history=WELCOME, draft="Ask Codex to do anything", lead=lead)
                self.delivery.capture.return_value = idle._replace(native_placeholder=True)
                self.delivery.attempted = False
                self.delivery.run.side_effect = [HELP, subprocess.CalledProcessError(1, "queue", stderr="no rollout found")]
                self.delivery.send.reset_mock()
                action = ActionKind.WAKE_LEAD if lead else ActionKind.NEXT
                code, output, line = self.invoke(action, lead=lead)
                self.assertEqual((code, output), refused("guarded composer fallback"))
                self.delivery.send.assert_called_once_with(self.target, self.delivery.capture.return_value, line)
                self.assertFalse(self.delivery.attempted)
        self._invocation.assert_not_called()
        self.delivery.run.assert_not_called()

    def test_bound_member_requires_the_same_process_and_verified_thread_before_queueing(self):
        line = FixedLine(ActionKind.NEXT, "member", program=cli._PROGRAM, folder=self.folder)
        bound = [31, "born", THREAD]
        for expected, shown in (([31, "replaced", THREAD], frame()), ([31, "born", OTHER], frame()),
                                (bound, frame(FOOTER + " · Ready"))):
            with self.subTest(expected=expected, shown=shown), self.assertRaisesRegex(cli.Refused, "bound Codex"):
                self.delivery.capture.return_value = shown
                self.delivery.deliver(line, self.target, bound=expected)
        self.delivery.run.assert_not_called()
        self.delivery.send.assert_not_called()
        self.delivery.capture.return_value = frame()
        self.assertTrue(self.delivery.deliver(line, self.target, bound=bound))

    def test_bound_thread_changes_after_paste_so_enter_is_withheld(self):
        line = FixedLine(ActionKind.INBOX, "member", program=cli._PROGRAM, folder=self.folder)
        self.delivery.send = Mock()
        self.delivery.capture.side_effect = [frame(), frame(), frame(f"{FOOTER} · {OTHER} · Ready", draft=line), frame()]
        with patch.object(codex_queue, "deliver", return_value=False), patch.object(time, "sleep"), \
                self.assertRaisesRegex(cli.Refused, "bound Codex"):
            self.delivery.deliver(line, self.target, bound=[31, "born", THREAD])
        self.delivery.send.assert_called_once_with(self.target, frame(), line)

    def test_welcome_needs_verified_placeholder_and_an_unchanged_frame(self):
        idle = frame(history=WELCOME, draft="Ask Codex to do anything")
        self.delivery.capture.return_value = idle
        code, output, _ = self.invoke(ActionKind.NEXT)
        self.assertEqual((code, output), refused("Codex composer is not recognizably idle and empty"))
        verified = idle._replace(native_placeholder=True)
        changed = frame(f"{FOOTER} · {OTHER} · Ready", history=WELCOME,
                        draft="Ask Codex to do anything")._replace(native_placeholder=True)
        self.delivery.capture.side_effect = [verified, changed]
        code, output, _ = self.invoke(ActionKind.NEXT)
        self.assertEqual((code, output), refused("Codex composer changed before typing"))
        self.delivery.capture.side_effect = [verified, verified]
        replaced = self.target._replace(processes=((30, "born"), (31, "replaced")))
        self.delivery.resolve.side_effect = [self.target, replaced]
        code, output, _ = self.invoke(ActionKind.NEXT)
        self.assertEqual((code, output), refused("team placement or process changed (before typing)", 4))
        self.delivery.run.assert_not_called()
        self.delivery.send.assert_not_called()

    def test_enqueues_fixed_lead_notices_with_an_unknown_context(self):
        self.delivery.capture.return_value = frame(f"gpt-0.1-sample · {THREAD} · Ready   Local  ⌃x b cycle", lead=True)
        code, output, line = self.invoke(ActionKind.WAKE_LEAD, lead=True)
        self.assertEqual((code, output), (0, "queued"))
        self.delivery.run.assert_called_with(self.binary, "queue", "--thread", THREAD, "--message", str(line))
        self.delivery.send.assert_not_called()
        self.assertEqual(self.stderr, "")

    def test_queue_failure_emits_a_stage_only_for_lead(self):
        for lead, failure, stage in (
            (False, subprocess.CalledProcessError(1, "private command"), ""),
            (True, subprocess.CalledProcessError(1, "private command"), "queue\n"),
            (True, subprocess.TimeoutExpired("private command", 1), "timeout\n"),
        ):
            with self.subTest(lead=lead, stage=stage):
                self.delivery.attempted = False
                self.delivery.capture.return_value = frame(lead=lead)
                self.delivery.run.side_effect = [HELP, failure]
                action = ActionKind.WAKE_LEAD if lead else ActionKind.NEXT
                code, output, _ = self.invoke(action, lead=lead)
                self.assertEqual(code, 5)
                self.assertIn("Do not retry automatically", output)
                self.assertNotIn(NO_ENTER, output)
                self.assertEqual(self.stderr, stage)
                self.delivery.send.assert_not_called()

    def test_lead_fallback_failure_reports_the_stage_and_preserves_send_counts(self):
        line = FixedLine(ActionKind.WAKE_LEAD, "lead", program=cli._PROGRAM, folder=self.folder)
        idle = frame(FOOTER, lead=True, status=False)
        draft = frame(FOOTER, draft=str(line), lead=True, status=False)._replace(x=2 + len(line))
        shown = (None, "\n".join(draft.rows))
        dialog = (None, "Allow it?\n› 1. Yes, proceed\n  2. No, stop\n\n  Press enter to confirm or esc to cancel\n")
        wrong = frame(FOOTER, draft="Unexpected draft", lead=True, status=False)
        cases = (
            ("before-paste", [wrong], shown, 2, 0, "composer is not recognizably idle and empty"),
            ("before-enter", [idle, idle], dialog, 5, 1, "approval dialog is open"),
            ("submission", [idle, idle, draft, draft], shown, 5, 2, "empty composer after Enter"),
        )

        def attempted(*args):
            self.delivery.attempted = True

        self.delivery.send.side_effect = attempted
        for stage, frames, screen, code, sends, message in cases:
            with self.subTest(stage=stage):
                self.delivery.attempted = False
                self.delivery.send.reset_mock()
                self.delivery.capture.side_effect = frames
                self.delivery.screen = Mock(return_value=screen)
                with patch.object(cli, "_PASTE_SETTLE", 0), patch.object(cli, "_SUBMISSION_WAIT", 0):
                    actual, output, _ = self.invoke(ActionKind.WAKE_LEAD, lead=True)
                self.assertEqual(actual, code)
                self.assertIn(message, output)
                self.assertEqual(output.splitlines()[-1] == NO_ENTER, code != 5)    # after typing nobody may repeat it
                self.assertEqual(NO_ENTER in output, code != 5)
                self.assertEqual(self.stderr, stage + "\n")
                self.assertEqual(self.delivery.send.call_count, sends)

    def test_the_project_reaches_the_queue_only_as_a_safe_name_that_fits(self):
        for project, width, label in (("example", 240, "(example) "), ("two words", 240, ""), ("x\n/clear", 240, ""), ("", 240, ""),
                                      ("example", 60, "")):
            for action, lead in ((ActionKind.NEXT, False), (ActionKind.WAKE_LEAD, True)):
                with self.subTest(project=project, width=width, action=action):
                    self.delivery.project, self.delivery.attempted = project, False
                    self.delivery.capture.return_value = frame(lead=lead)._replace(width=width)
                    self.delivery.run.side_effect = (HELP, f"Queued message {QUEUED} for thread {THREAD}.\n")
                    code, output, line = self.invoke(action, lead=lead)
                    self.assertEqual((code, output), (0, "queued"))
                    self.delivery.run.assert_called_with(self.binary, "queue", "--thread", THREAD, "--message", label + line)
        self.delivery.send.assert_not_called()

    def test_ready_status_requires_a_verified_layout_and_keeps_the_empty_input_guard(self):
        captured = frame()._replace(layout=None)
        self.assertIsNone(captured.idle())
        verified = codex_layout.verified_frame(captured, lambda: codex_layout.declared(31, self.delivery.env))
        self.assertEqual(verified.idle().thread_id, THREAD)
        for fake in (frame(f"{FOOTER} · {THREAD} · Working"),
                     frame(f"{FOOTER} · {THREAD} · Ready   Cloud"), frame(draft="Unsent draft")):
            with self.subTest(fake=fake):
                self.assertIsNone(codex_layout.verified_frame(fake._replace(layout=None), lambda: codex_layout.declared(31, self.delivery.env)).idle())
        self._invocation.return_value = [b"codex"], [b"HOME=/sample"]
        self.assertIsNone(codex_layout.verified_frame(captured, lambda: codex_layout.declared(31, self.delivery.env)).idle())

    def test_native_placeholder_requires_dim_evidence_from_the_same_frame(self):
        placeholder = "Ask Codex to do anything"
        plain = "› " + placeholder
        dimmed = "\x1b[1m›\x1b[0m \x1b[2m" + placeholder + "\x1b[22m"
        captured = frame(draft=placeholder)
        self.assertIsNone(captured.idle())
        self.assertTrue(codex_layout.dim_placeholder(plain, dimmed))
        self.assertIsNotNone(captured._replace(native_placeholder=True).idle())
        for styled in (plain, "\x1b[2m" + plain, dimmed.replace("[2m", "[7m"), dimmed.replace("[2m", "[38;5;2m")):
            self.assertFalse(codex_layout.dim_placeholder(plain, styled))

    def test_capture_rechecks_the_whole_frame_before_trusting_dim_text(self):
        del self.delivery.capture  # use the real capture with synthetic tmux output
        sample = frame(draft="Ask Codex to do anything")
        header = "\t".join((*self.target.pane, "2", "2", "240", "24"))
        screen = "\n".join((header, *sample.rows, ""))
        styled = "› \x1b[2mAsk Codex to do anything\x1b[22m\n"
        self.delivery.run.side_effect = [screen, screen + styled, screen, screen + sample.rows[2] + "\n"]
        self.assertEqual(self.delivery.capture(self.target), sample._replace(native_placeholder=True))
        self.assertEqual(self._invocation.call_args_list, [call(31), call(31)])
        self.assertEqual(self.delivery.run.call_args.args[-4:], ("-S", "2", "-E", "2"))
        self.assertEqual(self.delivery.capture(self.target), sample)
        for changed in (screen.replace("Prior", "Other"), screen.replace("240", "241"), screen.replace("%1", "%2")):
            self.delivery.run.side_effect = [screen, changed + styled]
            with self.assertRaises(cli.Refused):
                self.delivery.capture(self.target)

    def placeholder_redraw(self):
        sample = frame(draft="Ask Codex to do anything")
        with self.assertRaisesRegex(cli.Refused, "changed before the placeholder") as caught:
            codex_layout.captured_frame("\n".join(sample.rows), (sample.y, sample.x, sample.width, sample.height),
                                        False, lambda: LAYOUT, lambda y: (sample._replace(x=3), ""))
        return caught.exception

    def test_only_post_enter_placeholder_redraws_are_recaptured(self):
        redraw = self.placeholder_redraw()
        line = FixedLine(ActionKind.NEXT, "member", program=cli._PROGRAM, folder=self.folder)
        idle = frame(history=WELCOME, draft="Ask Codex to do anything")._replace(native_placeholder=True)
        sent = Mock()
        self.delivery.send = sent
        self.delivery.screen = Mock(return_value=(None, "› " + line))
        before_enter = [idle, idle]
        with patch.object(cli.time, "sleep"), patch.object(cli.time, "monotonic", return_value=0):
            for index in range(len(before_enter)):
                with self.subTest(capture=index):
                    sent.reset_mock()
                    self.delivery.capture.reset_mock()
                    self.delivery.capture.side_effect = [*before_enter[:index], redraw, *before_enter[index:]]
                    with self.assertRaises(cli.Refused) as caught:
                        self.delivery.deliver(line, self.target)
                    self.assertIs(caught.exception, redraw)
                    self.assertEqual(self.delivery.capture.call_count, index + 1)
                    self.assertEqual(sent.call_args_list, [])

            sent.reset_mock()
            self.delivery.capture.side_effect = [*before_enter, redraw, frame()]
            self.assertFalse(self.delivery.deliver(line, self.target))
            self.assertEqual(sent.call_args_list, [call(self.target, idle, line), call(self.target)])

    def test_clear_restarts_the_two_frame_check_after_a_placeholder_redraw(self):
        redraw = self.placeholder_redraw()
        line = FixedLine(ActionKind.CLEAR, "member")
        idle = frame()
        new = frame(f"{FOOTER} · {OTHER} · Ready", history=WELCOME,
                    draft="Ask Codex to do anything")._replace(native_placeholder=True)
        self.delivery.capture.side_effect = [idle, idle, redraw, new, redraw, new, new]
        self.delivery.send = Mock()
        self.delivery.screen = Mock(return_value=(None, "› /clear"))
        with patch.object(cli.time, "sleep"), patch.object(cli.time, "monotonic", return_value=0):
            self.assertFalse(self.delivery.deliver(line, self.target))
        self.assertEqual(self.delivery.capture.call_count, 7)
        self.assertEqual(self.delivery.send.call_args_list, [call(self.target, idle, line), call(self.target)])
        self.assertEqual(self.delivery.resolve.call_args_list, [call(self.target)] * 4)

        self.delivery.capture.reset_mock()
        changed = frame(f"{FOOTER} · {QUEUED} · Ready", history=WELCOME,
                        draft="Ask Codex to do anything")._replace(native_placeholder=True)
        self.delivery.capture.side_effect = [new, changed]
        with patch.object(cli.time, "monotonic", return_value=0):
            with self.assertRaisesRegex(cli.Refused, "new blank Codex chat"):
                self.delivery.verify_submission(self.target, clearing=idle)
        self.assertEqual(self.delivery.capture.call_count, 2)

    def test_submission_redraws_expire_and_other_capture_errors_escape(self):
        redraw = self.placeholder_redraw()
        other_error = cli.Refused(str(redraw), redraw.code)
        for clearing, deadline, message in ((False, 9, "empty composer after Enter"),
                                            (frame(), 0.4, "new blank Codex chat")):
            with self.subTest(clearing=bool(clearing)):
                now = 0.0
                captures = []
                self.delivery.deadline = deadline

                def sleep(seconds):
                    nonlocal now
                    now += seconds

                def capture(_):
                    captures.append(now)
                    raise redraw

                self.delivery.capture.side_effect = capture
                with patch.object(cli.time, "sleep", side_effect=sleep), patch.object(cli.time, "monotonic", side_effect=lambda: now):
                    with self.assertRaisesRegex(cli.Refused, message):
                        self.delivery.verify_submission(self.target, clearing=clearing)
                    self.assertGreater(len(captures), 1)
                    self.assertLess(captures[-1], min(deadline, cli._SUBMISSION_WAIT))
                    self.assertGreaterEqual(now + 0.12, min(deadline, cli._SUBMISSION_WAIT))
                    now = 0.0
                    self.delivery.capture.reset_mock()
                    self.delivery.capture.side_effect = [other_error, frame()]
                    with self.assertRaises(cli.Refused) as caught:
                        self.delivery.verify_submission(self.target, clearing=clearing)
                    self.assertIs(caught.exception, other_error)
                    self.delivery.capture.assert_called_once_with(self.target)
        self.delivery.send.assert_not_called()

    def test_missing_id_and_uuid_in_history_or_branch_use_the_guarded_route(self):
        frames = (
            frame(FOOTER, history=(THREAD, f"• Thread ID: {OTHER}"), status=False),
            frame(f"gpt-0.1-sample · ~/sample · {THREAD} · Context 20% left", status=False),
            frame(f"{FOOTER} · {THREAD}", status=False),
            frame(f"{THREAD} · {FOOTER}", status=False),
            frame(FOOTER + " · Ready"),
        )
        for current in frames:
            with self.subTest(current=current):
                self.delivery.capture.return_value = current
                self.delivery.send.reset_mock()
                self.assertEqual(self.invoke(ActionKind.NEXT)[:2], refused("guarded composer fallback"))
                self.delivery.send.assert_called_once()
        self.delivery.run.assert_not_called()

    def test_unverified_layout_or_scope_uses_the_guarded_route(self):
        for argv, env in (
                ([b"codex"], [b"HOME=/sample"]),
                ([b"codex", b"-c", STATUS.replace(b"thread-id", b"thread-name")], [b"HOME=/sample"]),
                ([b"codex", b"-c", STATUS, b"--remote", b"unix:///tmp/example"], [b"HOME=/sample"]),
                ([b"codex", b"-c", STATUS], [b"HOME=/sample", b"CODEX_HOME=/sample/other"]),
                ([b"codex", b"-c", STATUS], [b"HOME=/sample", b"HOME=/different"]),
        ):
            with self.subTest(argv=argv, env=env):
                self._invocation.return_value = argv, env
                self.assertEqual(self.invoke(ActionKind.NEXT)[:2], refused("guarded composer fallback"))
        self.delivery.run.assert_not_called()

    def test_missing_cli_capability_uses_the_guarded_route_before_any_attempt(self):
        for help_result in (HELP.replace("--message <TEXT>", ""), subprocess.CalledProcessError(2, "queue --help"),
                            subprocess.TimeoutExpired("queue --help", 0.6), OSError("unavailable")):
            with self.subTest(help_result=help_result):
                self.delivery.run.reset_mock()
                self.delivery.run.side_effect = [help_result]
                self.assertEqual(self.invoke(ActionKind.NEXT)[:2], refused("guarded composer fallback"))
                self.delivery.run.assert_called_once_with(self.binary, "queue", "--help", limit=0.6)
                self.assertFalse(self.delivery.attempted)

    def test_slash_actions_keep_the_guarded_route(self):
        self.delivery.project = "example"
        for action, lead in ((ActionKind.CLEAR, False), (ActionKind.COMPACT, False), (ActionKind.COMPACT, True)):
            with self.subTest(action=action):
                self.delivery.capture.return_value = frame(lead=lead)
                self.assertEqual(self.invoke(action, lead=lead)[:2], refused("guarded composer fallback"))
        self._invocation.assert_not_called()
        self.delivery.run.assert_not_called()

    def test_draft_and_conflicting_or_partial_uuids_block_delivery(self):
        for current in (frame(draft="Unsent words"), frame(f"{FOOTER} · {THREAD} · {OTHER} · Ready"),
                        frame(f"{FOOTER} · {THREAD} · {THREAD} · Ready"), frame(f"{FOOTER} · {THREAD[:-2]} · Ready"),
                        frame(f"gpt-0.1-sample · ~/sample · {THREAD} · {OTHER} · Context 20% left", status=False)):
            with self.subTest(current=current):
                self.delivery.capture.return_value = current
                self.assertEqual(self.invoke(ActionKind.NEXT)[0], 2)
        self.delivery.run.assert_not_called()
        self.delivery.send.assert_not_called()

    def test_target_or_frame_change_after_help_blocks_both_routes(self):
        changed = self.target._replace(processes=((30, "born"), (31, "replaced")))
        for pose, fresh in ((changed, frame()), (self.target, frame(f"{FOOTER} · {OTHER} · Ready")),
                            (self.target, frame(draft="Unsent words"))):
            with self.subTest(pose=pose, fresh=fresh):
                self.delivery.resolve.side_effect = [self.target, pose]
                self.delivery.capture.side_effect = [frame(), fresh]
                self.delivery.run.reset_mock()
                self.delivery.run.side_effect = [HELP]
                self.assertIn(self.invoke(ActionKind.NEXT)[0], (2, 4))
                self.delivery.run.assert_called_once_with(self.binary, "queue", "--help", limit=0.6)
        self.delivery.send.assert_not_called()

    def test_changed_executable_after_help_blocks_both_routes(self):
        def help_then_replace(*args, **kwargs):
            Path(self.binary).write_bytes(b"replacement")
            return HELP

        self.delivery.run.side_effect = help_then_replace
        self.assertEqual(self.invoke(ActionKind.NEXT)[0], 2)
        self.delivery.run.assert_called_once_with(self.binary, "queue", "--help", limit=0.6)
        self.delivery.send.assert_not_called()

    def test_wrong_pin_and_free_text_never_probe_or_enqueue(self):
        self.delivery.resolve.side_effect = cli.Refused("invalid saved pin")
        self.assertEqual(self.invoke(ActionKind.NEXT, locked=False)[0], 4)
        self.assertEqual(self.invoke(ActionKind.NEXT, raw="sample draft", locked=False)[0], 6)
        idle = frame()
        with self.assertRaisesRegex(TypeError, "fixed line"):
            codex_queue.deliver(self.delivery, self.target, idle, idle.idle(), "sample draft")
        self.delivery.run.assert_not_called()
        self.delivery.send.assert_not_called()

    def test_conflicting_configured_assistants_are_rejected_before_probing(self):
        cfg = {"meta": {"lead_panes": {"lead": "%1"}, "lead_agents": {"lead": "agy"}, "lead": ["lead"]},
               "members": {"member": {"agent": "agy"}}}
        for who, lead in (("member", False), ("lead", True)):
            self.delivery.who, self.delivery.lead = who, lead
            with self.subTest(who=who), patch.object(self.delivery, "probes") as probes:
                with self.assertRaisesRegex(cli.Refused, f"configured {who} assistant"):
                    self.delivery.placement({"%1": self.target.pane}, cfg, None)
                probes.assert_not_called()

    def test_any_queue_failure_is_uncertain_without_a_fallback(self):
        for outcome in (subprocess.CalledProcessError(1, "queue", stderr="invalid thread-store request: no rollout found"),
                        subprocess.TimeoutExpired("queue", 1),
                        OSError("could not execute"), f"Queued message {QUEUED} for thread {OTHER}.", ""):
            with self.subTest(outcome=outcome):
                self.delivery.attempted = False
                self.delivery.run.reset_mock()
                self.delivery.run.side_effect = [HELP, outcome]
                code, output, line = self.invoke(ActionKind.NEXT)
                self.assertEqual(code, 5)
                self.assertIn("Do not retry automatically", output)
                self.assertNotIn(NO_ENTER, output)
                self.assertEqual(self.delivery.run.call_args_list, [
                    call(self.binary, "queue", "--help", limit=0.6),
                    call(self.binary, "queue", "--thread", THREAD, "--message", str(line)),
                ])
                self.assertTrue(self.delivery.attempted)
        self.delivery.send.assert_not_called()
