"""Lead-only Codex telemetry on a private tmux server."""
from contextlib import closing, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from unittest.mock import patch

from test_eng import Case, eng
import dash
import loop


class LeadContext(Case):
    def setUp(self):
        super().setUp()
        self.socket = str(Path(self.dir, "lead-server"))
        self.start_server()
        self.addCleanup(self.tmux, "kill-server")

    def tmux(self, *args):
        return subprocess.run(["tmux", "-S", self.socket, *args], check=True, capture_output=True,
                              text=True, timeout=10).stdout.strip()

    def start_server(self):
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "test", "-x", "100", "-y", "26", "cat")

    def composer(self, footer, pane=None, prompt="›"):
        screen = f"{prompt} \r\n\r\n{footer}\x1b[1;3H"
        command = [sys.executable, "-c", f"import time; print({screen!r}, end='', flush=True); time.sleep(90)"]
        if pane:
            self.tmux("respawn-pane", "-k", "-t", pane, *command)
        else:
            pane = self.tmux("new-window", "-dP", "-F", "#{pane_id}", "-t", "test:", *command)
        end = time.monotonic() + 5
        while footer not in self.tmux("capture-pane", "-p", "-t", pane):
            self.assertLess(time.monotonic(), end, pane)
            time.sleep(0.05)
        return pane

    def pin(self, pane):
        cfg = eng.team()
        cfg["meta"].update(tmux=self.socket, lead_panes={"lead": pane})
        for member in cfg["members"].values():
            member.pop("pane", None)
        eng.config("lead", json.dumps(cfg))

    def status(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            eng.main(["status", *args])
        return out.getvalue()

    def test_displays_zero_without_polling_during_status_or_joining_pool(self):
        pane = self.composer("gpt-0.1-sample · Context 0% left")
        self.pin(pane)
        original = loop.codex_state

        def unlocked(cfg, target):
            with closing(sqlite3.connect(Path(self.team, "eng.db"), timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.rollback()
            return original(cfg, target)

        with patch("loop.codex_state", side_effect=unlocked) as probe:
            loop.one_round()
            status = json.loads(self.status("--json"))
            self.assertEqual(status.get("lead_context"), {"lead": {"context_left": 0}})
            self.assertEqual(status["leads"], {"lead": pane})
            self.assertNotIn("lead", status["members"])
            self.assertNotIn("lead", status["states"])
            self.assertIn("0% context left", self.status())
            row = dash.lead_rows(dash.snapshot(), 8)[0]
            self.assertIn("0% context left", "".join(text for text, _ in row))
            self.assertIn("Context remaining   0%", row.details)
            with patch("time.time", return_value=status["loop"]["beat"] + loop.DEAD + 1):
                self.assertEqual(eng.status()["lead_context"], {})
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[1], pane)

    def test_unknown_and_other_prompts_clear_the_previous_reading(self):
        pane = self.composer("gpt-0.1-sample · Context 42% left")
        self.pin(pane)
        for footer, prompt in (("gpt-0.1-sample · ? for shortcuts", "›"), ("Context 99% left", "❯")):
            with self.subTest(prompt=prompt):
                self.composer("gpt-0.1-sample · Context 42% left", pane)
                loop.one_round()
                self.assertEqual(eng.status().get("lead_context"), {"lead": {"context_left": 42}})
                self.composer(footer, pane, prompt)
                loop.one_round()
                self.assertEqual(eng.status()["lead_context"], {})
                self.assertNotIn("context left", self.status())
                details = dash.lead_rows(dash.snapshot(), 8)[0].details
                self.assertNotIn("Context remaining", "\n".join(details))

    def test_changed_pin_and_restarted_server_hide_old_readings(self):
        first = self.composer("gpt-0.1-sample · Context 31% left")
        second = self.composer("gpt-0.1-sample · Context 64% left")
        self.pin(first)
        loop.one_round()
        self.assertEqual(eng.status().get("lead_context"), {"lead": {"context_left": 31}})

        cfg = eng.team()
        cfg["meta"]["lead_panes"]["lead"] = second
        eng.write(cfg)  # The config file may have changed before the next loop round.
        self.assertEqual(eng.status()["lead_context"], {})
        loop.one_round()
        self.assertEqual(eng.status()["lead_context"], {"lead": {"context_left": 64}})

        self.tmux("kill-server")
        self.start_server()
        self.assertEqual(self.composer("gpt-0.1-sample · Context 19% left"), first)
        self.assertEqual(self.composer("gpt-0.1-sample · Context 87% left"), second)
        with patch("loop.codex_state", wraps=loop.codex_state) as probe:
            self.assertEqual(eng.status()["lead_context"], {})
            loop.one_round()
            self.assertEqual(eng.status()["lead_context"], {})
            probe.assert_not_called()
        self.pin(second)
        loop.one_round()
        self.assertEqual(eng.status()["lead_context"], {"lead": {"context_left": 87}})
        self.tmux("kill-pane", "-t", second)
        self.assertEqual(eng.status()["lead_context"], {})
