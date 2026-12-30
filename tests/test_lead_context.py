"""Lead observations and dashboard rows on a private tmux server."""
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
from domain.errors import No
from domain.notice import notice
from store import loop_notices
import dash
import lead_wake
import loop
import window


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
            pane = self.tmux("new-window", "-dP", "-n", "composer", "-F", "#{pane_id}", "-t", "test:", *command)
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
            data = dash.snapshot()
            row = dash.members_part(data, time.time(), 140)[4][0]
            self.assertEqual(row.key, ("lead", "lead"))
            for width in (40, 80, 140):
                screen = dash.Screen(False)
                screen.keys(b"L")
                view = dash.plain(screen.lines(width, 24))
                line = next(line for line in view.splitlines() if line.startswith("> "))
                self.assertNotIn(pane, line)
                for text in ("lead", "0 unread", "🧠0% left"):
                    self.assertIn(text, line)
                if width >= 80:
                    self.assertIn("idle", line)
                    self.assertIn("🔋   -", line)
                if width >= 100:
                    self.assertIn("gpt-0.1-sample", line)
            screen.keys(b" ")
            details = dash.plain(screen.lines(140, 24))
            location = self.tmux("display-message", "-p", "-t", pane, "#{session_name}:#{window_index} #{window_name} #{pane_id}")
            self.assertIn("tmux   " + location, details)
            self.assertIn("Agent   Codex", row.details)
            self.assertIn("Context remaining   0%", row.details)
            self.assertNotIn("Context   0 tokens", row.details)
            self.assertNotIn("Quota", details)
            with patch("window.select_window", return_value=True) as jump:
                for key in (b"\r", b"w"):
                    screen.keys(b"\x1b" + key)
                    self.assertEqual(jump.call_args.args[1], pane)
                self.assertEqual(jump.call_count, 2)
            with patch("time.time", return_value=status["loop"]["beat"] + loop.DEAD + 1):
                self.assertEqual(eng.status()["lead_context"], {})
                self.assertEqual(dash.snapshot()["lead_context"], {})
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[1], pane)

    def test_unknown_and_other_prompts_clear_the_previous_reading(self):
        pane = self.composer("gpt-0.1-sample · Context 42% left")
        self.pin(pane)
        for footer, prompt in (("gpt-0.1-sample · ? for shortcuts", "›"), ("Context 99% left", "❯")):
            with self.subTest(prompt=prompt):
                self.composer("gpt-0.1-sample xhigh flex · Context 42% left", pane)
                loop.one_round()
                self.assertEqual(eng.status().get("lead_context"), {"lead": {"context_left": 42}})
                self.assertEqual(dash.snapshot()["lead_context"]["lead"].get("effort"), "xhigh")
                self.composer(footer, pane, prompt)
                loop.one_round()
                self.assertEqual(eng.status()["lead_context"], {})
                self.assertNotIn("context left", self.status())
                row = dash.lead_rows(dash.snapshot(), 8)[0]
                self.assertNotIn("Context remaining", "\n".join(row.details))
                self.assertNotIn("Effort", "\n".join(row.details))
                text = "".join(t for t, _ in row)
                self.assertIn("🧠   -", text)
                self.assertNotIn("0k", text)
                self.assertEqual("gpt-0.1-sample" in row.details, prompt == "›")

    def test_configured_agents_share_member_metrics_and_drop_stale_readings(self):
        pane = self.composer("Context 91% left")
        self.pin(pane)
        cfg = eng.team()
        for agent, probe, observed in (
                ("agy", "loop.agy_state", dict(model="Example", effort="high")),
                ("claude", "loop.claude", dict(session="sample", model="claude-Example", since=time.time() - 75,
                                             used=4200, quota=3))):
            with self.subTest(agent=agent):
                cfg["meta"]["lead_agents"] = {"lead": agent}
                eng.write(cfg)
                with patch(probe, return_value=dict(state="busy", **observed)), patch("loop.codex_state") as codex:
                    loop.one_round()
                    codex.assert_not_called()
                data = dash.snapshot()
                data["lead_wake"].update(count=2, unanswered=True, tries=3, oldest=time.time())
                self.assertIn("Lead doesn't answer", dash.plain(dash.picture(data, 140, 42, time.time())))
                row = dash.members_part(data, time.time(), 140)[4][0]
                text = "".join(t for t, _ in row)
                for word in ("lead", "2 unread", "unanswered", "working", "Example"):
                    self.assertIn(word, text)
                self.assertNotIn(pane, text)
                self.assertNotIn("% left", text)
                self.assertIn(("unanswered", "red"), row)
                if agent == "agy":
                    self.assertIn("Effort   high", row.details)
                    self.assertIn("🧠   -", text)
                    self.assertIn("🔋   -", text)
                else:
                    self.assertIn("1m 🧠   4k 🆘  3%", text)
                    self.assertIn("Context   4,200 tokens", row.details)
                cfg["meta"]["lead_agents"] = {"lead": "codex"}
                eng.write(cfg)
                self.assertNotIn("Example", dash.plain(dash.picture(dash.snapshot(), 160, 40, time.time())))

    def test_default_claude_session_excludes_members_and_unmeasured_tokens(self):
        self.pin(self.composer("unknown", prompt="❯"))
        seen = dict(state="idle", session="example", used=0, name="ada")
        with patch("loop.claude", return_value=seen):
            loop.one_round()
            self.assertEqual(dash.snapshot()["lead_context"], {})
            seen["name"] = "lead"
            loop.one_round()
            self.assertEqual(dash.snapshot()["lead_context"]["lead"], {"agent": "claude", "state": "idle"})

    def test_claude_background_mark_keeps_the_current_model_effort_and_context(self):
        self.pin(self.composer("unrecognized footer", prompt="❯"))
        reading = dict(state="idle", session="sample", model="claude-earlier", effort="low", used=1000)
        with patch("loop.claude", return_value=reading):
            loop.one_round()
            self.assertEqual(json.loads(self.status("--json"))["lead_context"],
                             {"lead": {"model": "claude-earlier", "effort": "low"}})
            reading.update(state="shell", model="claude-example", effort="high", used=4200)
            loop.one_round()
            self.assertEqual(json.loads(self.status("--json"))["lead_context"],
                             {"lead": {"state": "shell", "model": "claude-example", "effort": "high", "used": 4200}})
            self.assertIn("idle (background command running)  4k context  claude-example high", self.status())
            data = dash.snapshot()
            self.assertEqual(data["lead_context"]["lead"]["state"], "shell")
            for width in (40, 80, 140):
                with self.subTest(width=width):
                    panel = dash.members_part(data, time.time(), width)
                    row = panel[4][0]
                    visible = dash.plain(dash.panel(panel, 1, width, 2, False)).splitlines()[1]
                    self.assertIn("[bg]", visible)
                    self.assertIn("🧠   4k", visible)
                    self.assertIn(("idle", "cyan"), [(text.strip(), colour) for text, colour in row])
                    self.assertIn("Background command running", row.details)
                    self.assertIn("Effort   high", row.details)
                    if width >= 80:
                        self.assertIn("example high", visible)

            reading.update(state="shell", model=None, effort=None, used=0, context_unknown=True)
            loop.one_round()
            self.assertEqual(json.loads(self.status("--json"))["lead_context"],
                             {"lead": {"state": "shell", "context_unknown": True}})
            self.assertIn("idle (background command running)", self.status())
            self.assertNotIn("claude-example", self.status())
            reading["state"] = "idle"
            loop.one_round()
            self.assertEqual(json.loads(self.status("--json"))["lead_context"], {})
            self.assertNotIn("background command running", self.status())
            self.assertNotIn("[bg]", "".join(t for t, _ in dash.members_part(dash.snapshot(), time.time(), 80)[4][0]))

    def test_shell_is_display_only_and_external_shell_readings_stay_hidden(self):
        self.pin(self.composer("unrecognized footer", prompt="❯"))
        cfg = eng.team()
        cfg["meta"]["lead_agents"] = {"lead": "claude"}
        eng.write(cfg)
        loop.mode("lead", "live")
        with eng.data() as db:
            loop_notices.insert(db, time.time() - 120, notice("NOW", "for the lead", None, None, "sample notice", "lead"))
        tmux = window.tmux

        def read_only(cfg, *args):
            self.assertNotEqual(args[0], "send-keys")
            return tmux(cfg, *args)

        with patch("loop.claude", return_value=dict(state="shell", session="sample", model="claude-example", used=4200)), \
             patch("window.tmux", side_effect=read_only), patch("lead_wake.deliver_line", wraps=lead_wake.deliver_line) as deliver:
            loop.one_round()
            self.assertEqual(dash.snapshot()["lead_context"]["lead"]["state"], "shell")
            with self.assertRaisesRegex(No, "not a verified agent"):
                lead_wake.request_compact("lead")
            deliver.assert_called_once()
            self.assertEqual(deliver.call_args.kwargs["seen"]["state"], "shell")
            self.assertEqual(dash.snapshot()["lead_wake"]["blocked_why"], "no input line is to be seen")
        with eng.data() as db:
            self.assertFalse((loop.value(db, "lead_cache_episodes") or {}).get("lead"))
            self.assertFalse(loop.value(db, "lead_send_active"))
        for agent in ("agy", "codex"):
            with self.subTest(agent=agent):
                cfg["meta"]["lead_agents"]["lead"] = agent
                eng.write(cfg)
                with patch(f"loop.{agent}_state", return_value=dict(state="shell", model="Example", context_left=24)):
                    loop.one_round()
                self.assertEqual(json.loads(self.status("--json"))["lead_context"], {})
                self.assertEqual(dash.snapshot()["lead_context"], {})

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
        self.assertEqual(dash.snapshot()["lead_context"], {})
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
        self.assertEqual(dash.snapshot()["lead_context"], {})
