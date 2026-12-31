"""An agy lead's proven conversation, last prompt and fresh chat, and one guarded line to exactly that lead."""
import json
from pathlib import Path
import os
import time
import unittest
from unittest.mock import patch

from test_eng import eng
import test_agy_context as context
import test_agy_snapshot as paired
import test_window
from agents import agy_lead, agy_snapshot
from agents.claude_probe import process_started
from domain.values import ActionKind, FixedLine
from engine import lead_reset_state
from store.state import SERVER_PIN, value
import lead_wake
import window

PID = paired.PID
CLOSE = "\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nExample\n</ADDITIONAL_METADATA>"


class Files:
    """Made-up status files and a transcript, as agy writes them for one process."""
    make_team, save = paired.Paired.make_team, paired.Paired.save

    def transcript(self, session="one", *prompts, raw=None, age=20, at=None):
        path = self.root / "brain" / session / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age if at is None else at))
        rows = [{"type": "GENERIC", "content": 'a tool printed "USER_INPUT"'}]
        for text in prompts:
            rows += [{"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{text}{CLOSE}", "created_at": stamp},
                     {"type": "PLANNER_RESPONSE", "content": "Example reply"}]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows) if raw is None else raw)
        return path

    def report(self, session="one", *, pid=PID, birth=None, age=5, path=None, **more):
        """One status line of this process."""
        path = path or self.root / "brain" / session / ".system_generated/logs/transcript.jsonl"
        self.save(f"agy-{pid}.owner.json", {"conversation_id": session, "birth": birth or self.birth}, age)
        if session:
            self.save(f"agy-{session}.json", {"conversation_id": session, "workspace": {"project_dir": str(self.project)},
                                              "transcript_path": str(path), "agent_state": "idle", **more}, age)


class Evidence(Files, unittest.TestCase):
    payload, tmux, event = paired.Paired.payload, paired.Paired.tmux, paired.Paired.event

    def setUp(self):
        paired.Paired.setUp(self)
        self.screen = True
        for name, new in (("_started_at", lambda birth: birth[0]), ("_new_chat", lambda *args: self.screen),
                          ("member_markers", lambda pid: set())):
            patcher = patch.object(agy_lead, name, new)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.report()

    def seen(self):
        return agy_lead.observe(self.tmux, {}, "%1", str(self.team), ["1", "2"])

    def test_identity_and_the_exact_last_prompt(self):
        self.transcript("one", "Example request", "Run: example\nsecond row")
        seen = self.seen()
        self.assertEqual((seen["_model_identity"], seen["session"]), ([PID, self.birth], "one"))
        self.assertEqual(seen["last_prompt"], "Run: example\nsecond row")
        self.assertAlmostEqual(seen["asked"], time.time() - 20, delta=2)
        self.assertFalse(seen["fresh_conversation"])     # it has a turn, whatever the screen shows

    def test_text_around_a_prompt_never_looks_like_the_exact_prompt(self):
        for text, expected in (("Run: x" + CLOSE + "\nmore", "Run: x" + CLOSE + "\nmore"), (" Run: x", " Run: x")):
            self.transcript("one", text)
            self.assertEqual(self.seen()["last_prompt"], expected)
        row = {"type": "USER_INPUT", "created_at": "2020-01-01T00:00:00Z"}
        for content in ("Run: x", "before <USER_REQUEST>\nRun: x" + CLOSE, "<USER_REQUEST>\nRun: x"):
            self.transcript(raw=json.dumps({**row, "content": content}) + "\n")
            self.assertEqual(self.seen()["last_prompt"], "")

    def test_fresh_needs_a_conversation_without_a_turn_and_an_empty_chat(self):
        self.assertTrue(self.seen()["fresh_conversation"])       # the status line came before any turn
        self.screen = False
        self.assertFalse(self.seen()["fresh_conversation"])
        self.screen = True
        self.report("")
        seen = self.seen()
        self.assertEqual((seen["session"], seen["fresh_conversation"]), (agy_lead.NO_CONVERSATION, True))
        self.assertIsNone(agy_lead.statusline.SAFE_ID.fullmatch(agy_lead.NO_CONVERSATION))
        self.report("two", context_window={"total_input_tokens": 0, "used_percentage": 0})
        self.transcript("two", "Example request")
        self.assertFalse(self.seen()["fresh_conversation"])      # an empty size proves nothing
        self.transcript("two")
        self.assertFalse(self.seen()["fresh_conversation"])      # nor does a transcript without a prompt

    def test_without_a_status_line_the_new_conversation_is_known_but_not_fresh(self):
        self.save(self.owner.name, {"conversation_id": "two", "birth": self.birth, "starting": True})
        self.assertEqual(self.seen(), {"_model_identity": [PID, self.birth], "session": "two", "fresh_conversation": False})

    def test_unproven_owners_and_files_give_nothing(self):
        self.transcript("one", "Example request")
        other = self.root / "brain/other/.system_generated/logs/transcript.jsonl"
        cases = {"birth": lambda: self.report(birth=[1, 1]), "path": lambda: self.report(path=other),
                 "relative": lambda: self.report(path="one/.system_generated/logs/transcript.jsonl"),
                 "cut row": lambda: self.transcript(raw='{"type": "USER_INPUT", "cont'),
                 "no owner": self.owner.unlink, "empty id of another process": lambda: self.report("", birth=[1, 1]),
                 "project": lambda: self.report(workspace={"project_dir": str(self.make_team("other")[0])})}
        for name, change in cases.items():
            with self.subTest(name):
                self.report()
                self.transcript("one", "Example request")
                self.assertTrue(self.seen())
                change()
                self.assertEqual(self.seen(), {})
        self.report()
        self.transcript("one", "Example request")
        self.births[7] = self.birth
        self.report(pid=7)
        self.assertEqual(self.seen(), {})                       # two processes claim the conversation

    def test_a_linked_or_shared_writable_transcript_is_not_read(self):
        path = self.transcript("one", "Example request")
        path.chmod(0o666)
        self.assertEqual(self.seen(), {})
        path.chmod(0o600)
        path.rename(path.with_name("real"))
        path.symlink_to(path.with_name("real"))
        self.assertEqual(self.seen(), {})

    def test_a_process_or_conversation_that_changes_during_the_look_gives_nothing(self):
        self.transcript("one", "Example request")
        real, calls = agy_snapshot._process, []

        def process(*args):
            calls.append(1)
            return real(*args) if len(calls) == 1 else ((PID, [1, 1]), ("/dev/example",))
        with patch.object(agy_snapshot, "_process", process):
            self.assertEqual(self.seen(), {})
        last, reads = agy_lead._last_prompt, []

        def prompt(*args):
            reads.append(1)
            return last(*args) if len(reads) == 1 else ("newer", 1.0, [1])
        with patch.object(agy_lead, "_last_prompt", prompt):
            self.assertEqual(self.seen(), {})

    def test_hooks_tell_a_finished_turn_from_background_work(self):
        self.transcript("one", "Example request")
        self.assertNotIn("hook_state", self.seen())
        for name, fields, expected in (("Stop", {"fully_idle": True}, "idle"), ("Stop", {"fully_idle": False}, "busy"),
                                       ("PreInvocation", {}, "busy")):
            self.event(name, **fields)
            self.report(age=1)                          # a later idle status line does not hide the work
            self.assertEqual(self.seen()["hook_state"], expected)
        self.event("Stop", age=30, fully_idle=True)
        self.assertNotIn("hook_state", self.seen())     # that turn ended before the last prompt

    def test_reset_observation_proves_evidence_with_no_token_threshold(self):
        base = {"agent": "agy", "state": "idle", "session": None, "pane": "%1", "pin": [["1", "2"]]}
        with patch.object(lead_wake, "folder", lambda: str(self.team)), patch("window.tmux", self.tmux), \
                patch.object(lead_wake.team_observation, "lead_agent", side_effect=lambda *args: dict(base)):
            self.assertEqual(lead_wake._observe({}, "lead", "%1", None, ["1", "2"]), base)
            self.assertEqual(lead_wake._observe_reset({}, "lead", "%1", None, ["1", "2"])["session"], "one")
            self.owner.unlink()
            self.assertFalse(lead_wake._observe_reset({}, "lead", "%1", None, ["1", "2"])["reset_capable"])
            base["agent"] = "codex"
            self.assertEqual(lead_wake._observe_reset({}, "lead", "%1", None, ["1", "2"]), base)


class Delivery(Files, test_window.Windows):
    """A real process named agy on a private tmux server."""
    setUpClass = classmethod(context.Adapter.setUpClass.__func__)
    launch, capture = context.Adapter.launch, context.Adapter.capture

    def start(self, **options):
        self.launch(lead=True, env=("-e", "ENG_MEMBER=", *options.pop("env", ())), **options)
        self.root = agy_lead.Path(self.dir).resolve()
        name = f"sample{len(list(self.root.glob('sample*')))}"
        self.project, self.status_team = self.make_team(name)
        self.pid = int(self.tmux("display-message", "-p", "-t", self.target, "#{pane_pid}"))
        self.birth, self.pin = process_started(self.pid), window.server(eng.team())
        self.speak("one")
        self.transcript("one", "Example request", age=0)
        self.event()
        self.received.unlink(missing_ok=True)

    def save(self, name, data, age=0):
        path = self.status_team / "status" / name
        path.write_text(json.dumps(data))
        path.chmod(0o600)

    def event(self, session="one", *, name="Stop", idle=True):
        self.save(f"agy-{session}.event.json", {"session_id": session, "event": name, "at": int(time.time()),
                                               "fully_idle": idle})

    def speak(self, session, **more):
        self.report(session, pid=self.pid, birth=self.birth, **more)

    def seen(self):
        return agy_lead.observe(window.run, eng.team(), self.target, str(self.status_team), self.pin)

    def send(self, line, *, seen=None, ready=lambda: True, authorized=lambda: True):
        return agy_lead.deliver(window.run, eng.team(), self.target, str(self.status_team), self.pin,
                                seen or self.seen(), line, ready, authorized)

    def lines(self):
        return self.received.read_text().splitlines() if self.received.exists() else []

    def fixed(self, action=ActionKind.LEAD_SAVE):
        return FixedLine(action, "lead", program=os.path.abspath(eng.__file__), folder=str(self.status_team))

    def test_clear_then_fresh_proof_then_the_fixed_line(self):
        clear = FixedLine(ActionKind.CLEAR, "lead")
        self.start(after=context.screen("New chat"))
        before = self.seen()
        self.assertEqual((before["session"], before["fresh_conversation"]), ("one", False))
        self.assertEqual(self.send(clear), "sent")
        self.assertEqual(self.lines(), [clear])
        self.assertFalse(self.seen()["fresh_conversation"])     # the screen alone is no proof
        for session in ("", "two"):
            self.speak(session)
            now = self.seen()
            self.assertTrue(now["fresh_conversation"])
            self.assertEqual(now["_model_identity"], before["_model_identity"])
            self.assertNotEqual(now["session"], before["session"])
        restore = self.fixed(ActionKind.LEAD_RESTORE)
        self.assertEqual(self.send(restore, seen=before), "blocked")
        self.assertEqual(self.send(restore, seen=now), "sent")
        self.assertEqual(self.lines(), [clear, restore])

    def test_an_unconfirmed_clear_is_uncertain_and_not_repeated(self):
        clear = FixedLine(ActionKind.CLEAR, "lead")
        self.start()
        self.assertEqual(self.send(clear), "uncertain")
        self.assertEqual(self.lines(), [clear])

    def test_busy_dialog_draft_and_background_work_get_no_input(self):
        tasks = "? for shortcuts    auto · Example Model · high · 2 task(s) · /tasks"
        for name, first in (("draft", context.screen(prompt="my draft")), ("tasks", context.screen(footer=tasks)),
                            ("busy", context.screen(footer="esc to interrupt    Example Model · medium")),
                            ("dialog", context.screen(footer=context.FOOTER + "\r\n" + context.CONFIRM))):
            with self.subTest(name):
                self.start(first=first)
                shown = self.capture()
                self.assertEqual(self.send(self.fixed()), "blocked")
                self.assertEqual((self.lines(), self.capture()), ([], shown))

    def test_a_caller_or_target_that_changes_never_gets_enter(self):
        for name, change in {"caller": lambda: False, "conversation": lambda: self.speak("two") or True,
                             "approval": None}.items():
            with self.subTest(name):
                self.start(echo=context.FOOTER + ("\n" + context.CONFIRM if name == "approval" else ""))
                seen, typed = self.seen(), []
                real = agy_lead.settle

                def settle(read):
                    real(read)
                    typed.append(name)
                    if name == "conversation":
                        change()
                with patch.object(agy_lead, "settle", settle):
                    result = self.send(self.fixed(), seen=seen, authorized=change if name == "caller" else lambda: True)
                self.assertEqual((result, self.lines(), typed), ("uncertain", [], [name]))
        self.start()
        shown = self.capture()
        self.assertEqual(self.send(self.fixed(), ready=lambda: False), "blocked")
        self.assertEqual(self.capture(), shown)

    def test_recheck_refuses_a_changed_draft_or_background_work(self):
        for change in ("typing", "hook", "footer"):
            with self.subTest(change=change):
                echo = context.FOOTER if change != "footer" else context.FOOTER + " · 2 task(s) · /tasks"
                self.start(echo=echo)
                real = agy_lead.settle

                def settle(read):
                    real(read)
                    if change == "typing":
                        self.tmux("send-keys", "-t", self.target, "-l", " intervening draft")
                        self.until(lambda: "intervening draft" in self.capture())
                    elif change == "hook":
                        self.event(idle=False)

                with patch.object(agy_lead, "settle", settle):
                    self.assertEqual(self.send(self.fixed()), "uncertain")
                self.assertEqual(self.lines(), [])

    def test_member_claims_exclude_the_configured_lead_pane(self):
        self.start()
        cfg = eng.team()
        cfg["members"]["ben"]["pane"] = self.target
        self.assertEqual(agy_lead.deliver(window.run, cfg, self.target, str(self.status_team), self.pin,
                                         self.seen(), self.fixed(), lambda: True, lambda: True), "blocked")
        self.start(env=("-e", "ENG_MEMBER=ben"))
        self.assertEqual(self.seen(), {})
        self.assertEqual(self.lines(), [])

    def test_only_a_fixed_line_on_the_pinned_server_is_typed(self):
        self.start()
        with self.assertRaises(TypeError):
            self.send("/clear")
        seen, self.pin = self.seen(), ["0", "0"]
        self.assertEqual(self.send(self.fixed(), seen=seen), "blocked")
        self.assertEqual(self.lines(), [])


    def reset_team(self, limit=None):
        cfg = eng.team()
        cfg["meta"]["lead_agents"] = {"lead": "agy"}
        if limit is not None:
            cfg["limits"]["lead_clear_tokens"] = {"lead": limit}
        scope = patch.dict(os.environ, {"ENG_DIR": str(self.status_team)})
        scope.start()
        self.addCleanup(scope.stop)
        eng.write(cfg)
        with eng.data() as db:
            value(db, "mode", "live")
            value(db, SERVER_PIN, self.pin)
        return cfg

    def loop_step(self):
        return lead_wake._cache_step(eng.team(), time.time())

    def acknowledge_restore(self, session, action):
        self.transcript(session, str(action), age=0)
        self.event(session, name="PreInvocation", idle=False)
        self.speak(session, agent_state="working")
        with eng.data() as db:
            self.assertTrue(lead_reset_state.blocks_wakes(db, "lead", time.time()))
        result = eng.do("lead-restore", "lead", {})
        with eng.data() as db:
            self.assertFalse(lead_reset_state.blocks_wakes(db, "lead", time.time()))
        return result

    def test_manual_clear_without_threshold_binds_the_owner_turn_and_preserves_the_wake_fence(self):
        self.start(after_clear=context.screen("New chat"))
        self.reset_team()
        handoff = Path(self.status_team, "handoff.md")
        handoff.write_text("Example handoff")
        def clear():
            return eng.do("clear", "lead", {"file": str(handoff)})
        eng.do("lead-guard", "lead", {"operation": "start"})
        self.no("reset guard is active", clear)
        eng.do("lead-guard", "lead", {"operation": "end"})
        asked = self.seen()["asked"]
        self.assertIn("Lead clear requested", clear())
        # Same exact text and timestamp, but a new turn in the transcript.
        self.transcript("one", "Example request", "Example request", at=asked)
        self.assertFalse(self.loop_step())
        with eng.data() as db:
            self.assertIn("new input", lead_reset_state.item(db, "lead")["problem"])
        self.assertEqual(self.lines(), [])
        self.assertIn("Lead clear requested", clear())
        self.event(idle=False)
        self.speak("one")           # a later idle snapshot cannot supersede the hook
        self.assertFalse(self.loop_step())
        self.event()
        self.assertTrue(self.loop_step())
        self.assertEqual(self.lines(), ["/clear"])
        self.assertFalse(self.loop_step())
        self.speak("two")
        self.assertTrue(self.loop_step())
        restore = self.fixed(ActionKind.LEAD_RESTORE)
        self.assertEqual(self.lines(), ["/clear", restore])
        self.assertIn(str(handoff), self.acknowledge_restore("two", restore))
        with patch.object(agy_lead, "observe", wraps=agy_lead.observe) as observer:
            self.assertFalse(self.loop_step())
            observer.assert_not_called()

    def test_automatic_threshold_coarse_save_time_and_fresh_conversation_proof(self):
        self.start(after_clear=context.screen("New chat"))
        self.reset_team(limit=100)
        self.speak("one", context_window={"total_input_tokens": 99, "used_percentage": 100})
        self.assertFalse(self.loop_step())
        self.event(idle=False)
        self.speak("one", context_window={"total_input_tokens": 100})
        with patch.object(lead_wake, "_send_reset", wraps=lead_wake._send_reset) as sender:
            self.assertFalse(self.loop_step())
            sender.assert_not_called()
        self.event()
        self.assertTrue(self.loop_step())
        save = self.fixed()
        self.assertEqual(self.lines(), [save])
        with eng.data() as db:
            saved = lead_reset_state.item(db, "lead")
        self.transcript("one", "Example request", str(save), at=int(saved["at"]))
        self.event(name="PreInvocation", idle=False)
        self.speak("one", agent_state="working", context_window={"total_input_tokens": 101})
        self.assertIn("Register", eng.do("lead-save", "lead", {}))
        Path(saved["file"]).write_text("Example handoff")
        self.assertIn("registered", eng.do("lead-save", "lead", {"file": saved["file"]}))
        self.assertFalse(self.loop_step())
        self.event()
        self.speak("one", context_window={"total_input_tokens": 102})
        self.assertTrue(self.loop_step())
        self.assertEqual(self.lines(), [save, "/clear"])
        self.assertFalse(self.loop_step())
        self.speak("two", context_window={"total_input_tokens": 0})
        self.transcript("two", "Already used")
        with patch.object(lead_wake, "_send_reset", wraps=lead_wake._send_reset) as sender:
            self.assertFalse(self.loop_step())
            sender.assert_not_called()
        self.speak("three")
        self.assertTrue(self.loop_step())
        restore = self.fixed(ActionKind.LEAD_RESTORE)
        self.assertEqual(self.lines(), [save, "/clear", restore])
        self.assertIn(saved["file"], self.acknowledge_restore("three", restore))


if __name__ == "__main__":
    unittest.main()
