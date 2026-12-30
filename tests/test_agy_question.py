"""Synthetic agy questions in the active tool menu."""
from types import SimpleNamespace
from unittest.mock import patch

from test_agy import COMMAND, GRANT, SPACED, screen
import test_ctx
from test_eng import eng
from test_loop import REAL_LOOK
from agents import agy
from agents.agy_delivery import Capture
from domain.values import ActionKind, FixedLine
import loop
import type_line


QUESTION = "Question 1/1: Permit this step?"
CHOICES = ("1. (Recommended) Deny", "2. Allow once", "3. Write-in...")
HINT = "↑/↓ Navigate, enter Select, esc Skip"
STATUS = "Model: Sample | Status: TOOL | Context: 30%"
MENU = "\n".join([QUESTION, "> " + CHOICES[0], *CHOICES[1:], HINT, STATUS])


class ToolQuestion(test_ctx.FakeLive):
    def setUp(self):
        super().setUp()
        cfg = eng.team()
        cfg["members"]["ada"].update(agent="agy", send=["start"], answer_send=["continue"])
        eng.write(cfg)
        self.member = cfg["members"]["ada"]
        self.pane = self.member["pane"]
        signs = patch("loop.signs", return_value=({}, {}))
        signs.start()
        self.addCleanup(signs.stop)

    def test_active_menu_has_question_and_numbered_choices(self):
        for text in (MENU, MENU.replace("\n" + STATUS, "    TOOL"),
                     MENU.replace(HINT + "\n" + STATUS, STATUS + "\n" + HINT),
                     MENU.replace(STATUS, "TOOL").replace("↑/↓ ", ""),
                     MENU.replace("> ", "").replace("2.", "❯ 2.").replace(", ", "  ")):
            with self.subTest(text=text):
                seen = agy.observe(text, 2, 0, 0)
                self.assertEqual(seen["state"], "waiting")
                self.assertEqual(seen["dialog"], " ".join((QUESTION, *CHOICES)))
        self.assertEqual(agy.observe(MENU, 2, 0, 1)["state"], "unreadable")

    def test_running_tool_without_an_active_question_is_busy(self):
        for text in (STATUS, "Reading input\nTOOL", MENU.replace(HINT, "Select"),
                     MENU.replace(QUESTION, "Earlier response"), MENU.replace("2.", "4."),
                     MENU.replace(HINT, HINT + "\nMore output"), MENU.replace(CHOICES[1], "")):
            with self.subTest(text=text):
                seen = agy.observe(text, 0, 0, 0)
                self.assertEqual(seen["state"], "busy")
                self.assertNotIn("dialog", seen)

    def test_old_menu_and_non_tool_screens_do_not_raise_a_question(self):
        text, y = screen(before=MENU.splitlines())
        self.assertEqual(agy.observe(text, y, 2, 0)["state"], "idle")
        for status in ("READY", "WORKING", "Some text about TOOL", ""):
            self.assertNotIn("dialog", agy.observe(MENU.replace(STATUS, status), 2, 0, 0))

    def reading(self, text, state=None):
        def tmux(cfg, command, *args):
            return "2 0 0 0 agy" if command == "display-message" else text
        member = dict(self.member, state=["check"]) if state else self.member
        with patch("window.tmux", tmux), patch("loop.asked", return_value=dict(state=state, used=42, since=None)):
            return REAL_LOOK(member, None)

    def test_notice_text_does_not_carry_control_characters(self):
        seen = self.reading(MENU.replace("Permit", "Permit\x1b\u202e"))
        self.assertEqual(seen["dialog"], " ".join((QUESTION, *CHOICES)))

    def test_question_wins_over_state_command_and_preserves_usage(self):
        for state in ("idle", "busy", "shell", "unreadable"):
            seen = self.reading(MENU, state)
            self.assertEqual((seen["state"], seen["used"]), ("waiting", 42))
            self.assertIn(QUESTION, seen.get("dialog", ""))

    def test_one_immediate_notice_per_open_question_even_with_running_work(self):
        task = self.add(only=["ada"])
        self.gets("ada", task)
        def show(text, later):
            self.states[self.pane] = self.reading(text, "busy")
            self.round(later)
            return [n for n in self.lead_notices() if "ada" in n["text"]]
        notices = show(MENU, 0)
        self.assertEqual(len(notices), 1)
        self.assertEqual((notices[0]["mark"], notices[0]["helper"]), ("NOW", "lead"))
        for part in (QUESTION, *CHOICES):
            self.assertIn(part, notices[0]["text"])
        moved = MENU.replace("> ", "").replace("2.", "> 2.")
        self.assertEqual(show(moved, loop.REMIND + 10), notices)
        self.assertEqual(len(show(MENU.replace("this step", "another step"), 1)), 2)
        show("Starting\nWorking\nTOOL", 1)
        self.assertEqual(len(show(MENU, 1)), 3)
        self.assertEqual(self.typed, [])

    def test_command_notifies_once_without_copying_or_sending(self):
        menu = COMMAND.replace("echo sample", "echo sample\n  secret argument")
        text = self.permission_notice(menu)
        self.assertIn("Run this command?", text)
        self.assertNotIn("sample", text)
        self.assertNotIn("secret", text)

    def test_grant_menu_overrides_busy_and_notifies_once_without_input(self):
        self.grant_is_told_once(GRANT)

    def test_spaced_grant_menu_is_told_the_same_way(self):
        self.grant_is_told_once(SPACED)

    def grant_is_told_once(self, menu):
        text = self.permission_notice(menu)
        self.assertIn("tool:manage_task", text)
        self.assertIn("Grant requested permission?", text)

    def permission_notice(self, menu):
        self.gets("ada", self.add(only=["ada"]))
        self.states[self.pane] = self.reading(menu, "busy")
        self.round()
        self.assertEqual(len(self.lead_notices()), 1)
        notice, = self.lead_notices()
        self.assertEqual((notice["mark"], notice["helper"]), ("NOW", "lead"))
        self.states[self.pane] = self.reading(menu, "idle")
        with patch("loop.invoke_send") as send:
            self.round(loop.REMIND + 1)
            send.assert_not_called()
        self.assertEqual(self.lead_notices(), [notice])
        self.assertEqual(self.typed, [])
        return notice["text"]

    def test_timed_and_managed_wakes_cannot_send(self):
        self.add(only=["ada"])
        with eng.data() as db:
            loop.value(db, "timed_wakes", {"ada": "timed ada"})
        for managed in (False, True):
            cfg = eng.team()
            cfg["members"]["ada"]["manage_context"] = managed
            eng.write(cfg)
            self.states[self.pane] = self.reading(MENU, "idle")
            with patch("loop.invoke_send") as send, patch("window.type_line") as typed:
                self.round(loop.TELL)
                send.assert_not_called()
                typed.assert_not_called()
        self.assertEqual(len([n for n in self.lead_notices() if "ada" in n["text"]]), 1)

    def test_prepared_external_job_is_blocked_on_recheck(self):
        cfg = loop.placed(eng.team(), seen=({}, {}))
        member = cfg["members"]["ada"]
        job = dict(who="ada", key="next ada", external=(cfg, member), notice=dict(types=loop.NEXT, task=None),
                   cmd=member["send"], text=loop.line(loop.NEXT, "ada"))
        with patch("loop.placed", return_value=cfg), patch("loop.look", return_value=self.reading(MENU)), \
             patch("loop.invoke_send", side_effect=AssertionError("unexpected send")) as invoke:
            loop.run_send(job, self.now)
            invoke.assert_not_called()

    def test_no_member_or_lead_literal_or_enter(self):
        capture = Capture((), 2, 0, 80, MENU)
        with patch("type_line.server_pin", return_value=self.fake_server), patch("type_line.check_lead"), \
             patch("loop.agy_ready", return_value=True), patch.object(Capture, "read", return_value=capture), \
             patch("window.type_line", side_effect=AssertionError("unexpected typing")) as typed:
            for lead, text in ((False, loop.line(loop.NEXT, "ada")), (False, loop.line(loop.STOP, "ada")),
                               (True, FixedLine(ActionKind.COMPACT, "lead")),
                               (True, FixedLine(ActionKind.WAKE_LEAD, "lead", program=eng.__file__, folder=self.team))):
                args = SimpleNamespace(lead=lead, who="lead" if lead else "ada", prompt=">")
                with self.assertRaisesRegex(ValueError, "no default idle"):
                    type_line.deliver_agy(args, eng.team(), self.member, self.pane, text)
            typed.assert_not_called()
