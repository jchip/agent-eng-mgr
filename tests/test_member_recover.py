"""An owned member and a manually attached neighbor on a private server."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_team_launch as fixture
from test_eng import eng
from store.state import SERVER_PIN, read, value
import team_launch
import team_start
import team_resize
import window


@unittest.skipUnless(Path("/bin/zsh").exists(), "needs zsh")
class Recover(fixture.Startup):
    locals().update({name: None for name in dir(fixture.Startup) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        os.environ.update(SHELL="/bin/zsh", ZDOTDIR=str(self.root), CODEX_HOME=str(self.root / "settings"))
        (self.root / ".zshrc").write_text("unset HISTFILE\nPROMPT='sample\n❯ '\n"
                                         "precmd() { if [[ -e calls ]]; then PROMPT='" + " " * 49 + "❯ '; fi }\n")
        standin = fixture.FAKE.replace("signal.signal(signal.SIGTERM, stop)", "")
        (self.root / "codex").write_text(f"#!{fixture.PYTHON}\n" + standin)
        self.cfg, self.pane, _ = self.worker()
        self.other = self.tmux("new-window", "-dP", "-F", "#{pane_id}", "cat").strip()
        self.cfg["members"]["two"]["pane"] = self.other
        eng.write(self.cfg)
        self.record = team_launch.records()["panes"]["one"]
        with eng.data() as db:
            value(db, SERVER_PIN, window.server(self.cfg))
            value(db, "had_env", ["one"])
            value(db, "states", {"one": {"state": "gone"}, "two": {"state": "busy"}})

    def returned(self):
        self.assertTrue(team_launch.owned(self.cfg, "one", self.pane))
        os.kill(self.record["pid"], signal.SIGTERM)
        self.until(lambda: self.tmux("display-message", "-pt", self.pane, "#{cursor_x}").strip() == "51")
        screen = self.tmux("capture-pane", "-pJt", self.pane)
        self.assertIn("terminated", screen)
        self.assertTrue(screen.rstrip().endswith(" " * 49 + "❯"))

    def recover(self, *opts, who="lead", member="one", error=None):
        result = subprocess.run([sys.executable, self.program, "team", "recover", member,
                                 "--dir", self.team, "--from", who, *opts], capture_output=True, text=True, timeout=8)
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_one_returned_shell_in_a_mixed_team(self):
        self.returned()
        self.no("ownership of two", team_start.existing, self.cfg, None, state=team_launch.records())
        neighbor = self.tmux("display-message", "-pt", self.other, team_launch.FORM)
        config = self.file.read_bytes()
        self.assertIn("PLAN", self.recover())
        self.assertEqual(team_launch.records()["panes"]["one"], self.record)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("recovered one", self.recover("--apply"))
        self.ready(2, self.pane)
        self.assertEqual(*self.calls())
        current = team_launch.records()["panes"]["one"]
        self.assertEqual(current["shell"], self.record["shell"])
        self.assertEqual(current["prompt"], self.record["prompt"])
        self.assertTrue(team_launch.owned(self.cfg, "one", self.pane))
        self.assertEqual(self.file.read_bytes(), config)
        self.assertEqual(self.tmux("display-message", "-pt", self.other, team_launch.FORM), neighbor)
        with eng.data() as db:
            self.assertEqual(read(db, "states"), {"two": {"state": "busy"}})
            self.assertEqual(read(db, "replaced"), {"one": 1})

    def test_no_stop_and_no_unowned_pane(self):
        self.recover("--apply", error="NOT DONE")
        self.recover("--apply", member="two", error="NOT DONE")
        self.recover("--apply", who="two", error="only lead")
        self.recover("--apply", "--model", "other", error="team recover")
        self.assertEqual(team_launch.records()["panes"]["one"], self.record)
        self.assertTrue(team_launch.owned(self.cfg, "one", self.pane))
        self.assertEqual(len(self.calls()), 1)

    def test_drafts_on_both_sides_of_the_cursor(self):
        self.returned()
        with patch.object(team_launch.InputLineGuard, "launch", side_effect=AssertionError("typed into a draft")):
            for draft, keys in (("draft > ", []), ("draft", ["C-a"]), ("   ", ["C-a"])):
                with self.subTest(draft=draft):
                    self.tmux("send-keys", "-t", self.pane, "-l", draft)
                    if keys:
                        self.tmux("send-keys", "-t", self.pane, *keys)
                    before = self.tmux("capture-pane", "-pJt", self.pane)
                    with self.assertRaisesRegex(SystemExit, "prompt"):
                        eng.main(["team", "recover", "one", "--apply", "--from", "lead"])
                    self.assertEqual(self.tmux("capture-pane", "-pJt", self.pane), before)
                    self.tmux("send-keys", "-t", self.pane, "C-c")
                    self.until(lambda: self.tmux("display-message", "-pt", self.pane, "#{cursor_x}").strip() == "51")

    def test_recovery_respects_work_identity_and_lead_fences(self):
        self.returned()

        def refused(reason):
            with self.assertRaisesRegex(SystemExit, reason):
                eng.main(["team", "recover", "one", "--apply", "--from", "lead"])

        with patch("team_launch._run", side_effect=AssertionError("unsafe launch")):
            with team_resize._alone():
                refused("another aem team")
            with patch.dict(os.environ, ENG_MEMBER="two"):
                refused("a member cannot")
            with patch("window.carriers", return_value={self.other: {"one"}}):
                refused("conflicting member")
            for key, data, text in (("lead_send_active", {"pid": os.getpid()}, "lead delivery"),
                                    ("timed_wakes", {"one": None}, "pending work"),
                                    (SERVER_PIN, ["0", "0"], "pinned member")):
                with eng.data() as db:
                    previous = read(db, key)
                    value(db, key, data)
                refused(text)
                with eng.data() as db:
                    value(db, key, previous or {})
            task = self.add()
            with eng.data() as db:
                eng.put(db, task, member="one", state="WAITS")
            refused("task .* WAITS")
        self.assertEqual(len(self.calls()), 1)

    def test_changed_pane_directory_and_shell(self):
        self.returned()
        member = self.cfg["members"]["one"]
        with patch.dict(member, pane=self.other):
            eng.write(self.cfg)
            self.recover("--apply", error="NOT DONE")
        with patch.dict(self.cfg["meta"], repo=self.team):
            eng.write(self.cfg)
            self.recover("--apply", error="shell directory")
        eng.write(self.cfg)
        self.assertIsNotNone(self.tmux("respawn-pane", "-k", "-t", self.pane))
        self.recover("--apply", error="shell")
        self.assertEqual(len(self.calls()), 1)
