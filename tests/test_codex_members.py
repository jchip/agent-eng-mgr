"""Codex members on a private tmux server alongside a fake session and a status script."""
import json, subprocess, sys
from pathlib import Path
from unittest import mock

from test_eng import ROOT, eng
from test_window import Windows
import loop, shuffle


class CodexMembers(Windows):
    def setUp(self):
        super().setUp()
        self.sent = Path(self.dir, "deliveries")
        self.send = [sys.executable, "-c",
                     "import sys; open(sys.argv[1], 'a').write(' '.join(sys.argv[2:]) + ' ' + sys.stdin.read())",
                     str(self.sent), "{pane}"]

    def configure(self, **options):
        self.settings(lambda c: c["members"]["ben"].update(agent="codex", **options))

    def composer(self, footer="gpt-0.1-sample high · Context 37% left", draft="", who="ben"):
        screen = "› " + draft + "\r\n\r\n" + footer + "\x1b[1;3H"
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-e", "ENG_MEMBER=" + who,
                         sys.executable, "-c", f"import time; print({screen!r}, flush=True, end=''); time.sleep(90)")
        self.until(lambda: "›" in self.tmux("capture-pane", "-p", "-t", pane))
        return pane

    def status(self):
        return eng.status()["states"]["ben"]

    def test_config_and_mixed_status_json(self):
        self.no("members.ben.agent", self.settings, lambda c: c["members"]["ben"].update(agent="unknown"))
        self.composer()
        self.configure()
        self.settings(lambda c: c["members"]["cleo"].update(state=[sys.executable, "-c", "print('idle 600 12')"]))
        self.round()
        out = subprocess.check_output([sys.executable, str(Path(ROOT, "eng", "eng.py")), "status", "--json",
                                       "--dir", self.team], text=True, timeout=15)
        states = json.loads(out)["states"]
        self.assertIn("session", states["ada"])
        self.assertEqual((states["cleo"]["used"], states["cleo"]["quota"]), (600, 12))
        s = states["ben"]
        self.assertEqual((s["agent"], s["state"], s["model"], s["context_left"]), ("codex", "idle", "gpt-0.1-sample", 37))
        self.assertEqual(s.get("effort"), "high")
        self.assertEqual(s["used"], 0)
        self.assertIsNone(s.get("quota"))
        self.assertNotIn("session", s)

    def test_effort_disappears_when_footer_no_longer_reports_it(self):
        pane = self.composer()
        self.configure()
        self.round()
        self.assertEqual(self.status().get("effort"), "high")
        self.tmux("kill-pane", "-t", pane)
        self.composer("gpt-0.1-sample flex · Context 37% left")
        self.round(20)
        self.assertEqual(self.status()["model"], "gpt-0.1-sample")
        self.assertNotIn("effort", self.status())

    def test_invalidating_the_model_during_a_round_also_drops_effort(self):
        self.composer()
        self.configure()
        original = loop.read_timer

        def change_agent(cfg, member, state, now):
            if member.get("agent") == "codex":
                self.settings(lambda c: c["members"]["ben"].pop("agent"))
            return original(cfg, member, state, now)

        with mock.patch("loop.read_timer", side_effect=change_agent):
            self.round()
        self.assertNotIn("ben", eng.status()["states"])        # the whole round was discarded
        self.round()
        self.assertNotIn("model", self.status())
        self.assertNotIn("effort", self.status())

    def test_no_number_fallback_or_ambiguous_delivery(self):
        self.configure(pane=self.tmux("display-message", "-p", "-t", "t:0", "#{pane_id}"), send=self.send)
        self.add(only=["ben"])
        self.live()
        self.round()
        self.assertEqual((self.status()["state"], self.status()["agent"]), ("gone", "codex"))
        self.assertNotIn("pane", loop.placed(eng.team())["members"]["ben"])
        self.composer()
        self.composer()
        self.round(200)
        self.assertIn("more than one claim", self.status()["why"])
        self.assertFalse(self.sent.exists())

    def test_conflicting_identity_and_lead_pane_are_rejected(self):
        self.configure()
        pane = self.composer()
        cfg = eng.team()
        self.assertIn("ben", loop.placed(cfg, seen=({}, {pane: {"ben", "unknown"}}))["lost"])
        cfg["meta"]["lead_panes"] = {"lead": pane}
        self.assertIn("ben", loop.placed(cfg)["lost"])

    def test_waiting_busy_unreadable_and_copy_mode_never_dispatch(self):
        self.configure(send=self.send, answer_send=self.send)
        self.add(only=["ben"])
        self.live()
        for state, options in (("busy", dict(footer="esc to interrupt")), ("waiting", dict(draft="draft")),
                               ("unreadable", dict(footer="unknown")), ("unreadable", {})):
            with self.subTest(state=state, options=options):
                pane = self.composer(**options)
                if not options:
                    self.tmux("copy-mode", "-t", pane)
                self.round()
                self.round(200)
                self.assertEqual(self.status()["state"], state)
                self.assertFalse(self.sent.exists())
                self.tmux("kill-pane", "-t", pane)

    def test_idle_delivers_only_through_configured_commands(self):
        pane = self.composer("Context 0% left")
        self.configure(send=self.send + ["start"], answer_send=self.send + ["resume"], context=1)
        task = self.add(only=["ben"])
        self.live()
        with mock.patch("window.type_line", side_effect=AssertionError("unexpected typing")):
            self.round()
            self.round(200)
            self.assertEqual(self.status()["context_left"], 0)
            self.gets("ben", task)
            eng.report("ben", task, "QUESTION", "Continue?")
            eng.answer("lead", task, "continue")
            self.round()
            loop.save("ben", self.file)
            self.round(200)
        self.assertEqual(self.sent.read_text().splitlines(), [f"{pane} {route} {loop.line('next', 'ben')}" for route in ("start", "resume")])

    def test_without_send_no_typing_session_or_clear(self):
        pane = self.composer()
        self.configure()
        self.add(only=["ben"])
        self.assertNotIn("ben", self.live().split("It types to ")[1].split(".")[0])
        with mock.patch("window.type_line", side_effect=AssertionError("unexpected typing")):
            self.round()
            self.round(200)
        with eng.data() as db:
            self.assertFalse(eng.col(db, "SELECT types FROM notice WHERE member = 'ben' AND types IS NOT NULL"))
            with mock.patch("loop.tops", return_value={pane: {"name": "other", "pid": 1}}):
                self.assertNotIn("ben", shuffle.pins(db, eng.team(), eng.team()))
        with mock.patch("loop.claude", side_effect=AssertionError("unexpected session")):
            self.assertEqual(loop.session_of(eng.team(), "ben"), {})

    def test_explicit_state_command_is_preserved(self):
        self.composer()
        self.configure(state=[sys.executable, "-c", "print('busy 123 45')"], context=100)
        self.round()
        s = self.status()
        self.assertEqual((s["agent"], s["state"], s["used"], s.get("quota")), ("codex", "busy", 123, 45))
        with eng.data() as db:
            self.assertIsNone(eng.over_limit(db, eng.team(), "ben"))

    def test_missing_answer_command_does_not_start_over(self):
        self.composer()
        self.configure(send=self.send)
        task = self.add(only=["ben"])
        self.gets("ben", task)
        eng.report("ben", task, "QUESTION", "Continue?")
        eng.answer("lead", task, "continue")
        self.live()
        self.round()
        self.round(200)
        self.assertFalse(self.sent.exists())

    def test_pane_enters_copy_mode_before_send(self):
        pane = self.composer()
        self.configure(send=self.send)
        self.add(only=["ben"])
        self.live()
        judge = loop.judge
        def changed(*args):
            actions = judge(*args)
            self.tmux("copy-mode", "-t", pane)      # after the observation, before delivery
            return actions
        with mock.patch("loop.judge", changed):
            self.round()
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_in_mode}").strip(), "1")
        self.assertFalse(self.sent.exists())
        self.tmux("send-keys", "-t", pane, "-X", "cancel")
        self.round()
        self.assertEqual(self.sent.read_text().splitlines(), [f"{pane} {loop.line('next', 'ben')}"])
