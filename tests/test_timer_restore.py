"""Only a current timer observation may reach the loop's rules."""
import json, subprocess, sys, time
from pathlib import Path
from unittest import mock

from test_eng import ROOT, eng
from test_loop import Loop
import dash, loop
from views.timers import stamp, timers_part


class Restore(Loop):
    def setUp(self):
        super().setUp()
        self.who = next(iter(eng.team()["members"]))
        self.screen = None
        def capture(cfg, cmd, *args):
            if cmd == "capture-pane":
                if isinstance(self.screen, Exception):
                    raise self.screen
                return self.screen
        for p in (mock.patch("loop.signs", return_value=({}, {})), mock.patch("window.seats", return_value=None),
                  mock.patch("window.tmux", capture)):
            p.start()
            self.addCleanup(p.stop)

    def seed(self, end, **extra):
        with eng.data() as db:
            loop.value(db, "states", {self.who: dict(state="shell", since=self.now, used=5000, timer_end=end, **extra)})

    def rows(self):
        return timers_part(dash.snapshot(), self.now)[4]

    def unconfirmed(self, end):
        row, = self.rows()
        self.assertEqual(row.key, ("timer", self.who))
        self.assertIn("unconfirmed", "".join(t for t, _ in row))
        self.assertIn("last known", " ".join(row.details).lower())
        self.assertIn("Ends   " + stamp(end), row.details)
        self.assertNotIn("timer_end", eng.status()["states"][self.who])

    def test_restart_then_missing_member_and_expiry(self):
        end = self.now + 600
        self.seed(end, command=["ignored"])
        subprocess.run([sys.executable, "-B", "-c", """
import eng, loop, window
loop.signs = lambda cfg: ({}, {})
window.seats = lambda cfg: None
loop.look = lambda m, seat: None
loop.one_round()
"""], cwd=Path(ROOT, "eng"), check=True, timeout=10)
        self.unconfirmed(end)
        saved = eng.status()["states"][self.who]
        self.assertNotIn("command", saved)
        self.assertEqual(saved["used"], 0)
        for state in ("gone", "unknown", "unreadable"):
            self.set(self.who, state)
            self.round(100)
            self.unconfirmed(end)
        self.now = end
        self.assertFalse(self.rows())
        self.round()
        self.now -= 1
        self.assertFalse(self.rows())

    def test_failed_capture_is_display_only_until_reconfirmed(self):
        self.gets(self.who, self.add())
        self.set(self.who, "shell")
        end = self.now + 1200
        self.seed(end)
        for self.screen in (None, "", "20m timer running\nno prompt", subprocess.TimeoutExpired("tmux", 10)):
            self.assertFalse(any(n[0] == "ACT" for n in self.round(10)))
            self.unconfirmed(end)
        self.screen = ">\n[" + time.strftime("%H:%M:%S", time.localtime(end - 1200)) + "] 20m timer running"
        self.assertTrue(any("aem later" in n[3] for n in self.round(10)))
        self.assertNotIn("unconfirmed", " ".join(self.rows()[0].details))
        self.assertEqual(eng.status()["states"][self.who]["timer_end"], int(end))

    def test_repeated_duration_does_not_slide_or_restart(self):
        self.screen = ">\n10m timer running"
        self.set(self.who, "shell")
        self.round()
        end = self.now + 600
        self.screen = None
        self.set(self.who, "shell")
        self.round(30)
        self.screen = ">\n10m timer running"
        self.set(self.who, "shell")
        self.round(30)
        self.assertIn("Ends   " + stamp(end), self.rows()[0].details)
        for self.screen in (None, ">\n10m timer running", ">\n10m timer running"):
            self.round(540 if self.screen is None else 60)
            self.assertFalse(self.rows())
        self.screen = ">\nready"
        self.round()
        self.screen = ">\n10m timer running"
        self.round()
        self.assertEqual(eng.status()["states"][self.who]["timer_end"], self.now + 600)

    def test_idle_ends_a_native_timer_but_an_external_idle_screen_may_be_unreadable(self):
        end = self.now + 1200
        self.seed(end)
        self.set(self.who, "idle")
        self.round()
        self.assertFalse(self.rows())
        cfg = eng.team()
        cfg["members"][self.who]["state"] = ["status"]
        eng.config("lead", json.dumps(cfg))
        self.seed(end)
        self.round()
        self.unconfirmed(end)
        self.screen = ">\nready"
        self.round()
        self.assertFalse(self.rows())

    def test_replacement_and_readable_cancellation(self):
        self.seed(self.now + 1800)
        self.set(self.who, "shell")
        self.screen = ">\n5m timer running"
        self.round()
        end = self.now + 300
        self.screen = None
        self.round(10)
        self.unconfirmed(end)
        self.screen = "20m timer running\n>\nready"
        self.round(10)
        self.assertFalse(self.rows())
        self.screen = None
        self.round(10)
        self.assertFalse(self.rows())

    def test_no_transfer_to_another_session_or_member(self):
        self.seed(self.now + 600, session="old")
        self.round()
        self.set(self.who, "shell", session="new")
        self.round()
        self.assertFalse(self.rows())
        self.seed(self.now + 600)
        cfg = eng.team()
        cfg["members"]["replacement"] = cfg["members"].pop(self.who)
        eng.config("lead", json.dumps(cfg))
        self.assertFalse(self.rows())
        self.round()
        self.assertFalse(self.rows())

    def test_invalid_or_expired_deadlines_are_ignored(self):
        self.set(self.who, "unreadable")
        for end in ("later", float("inf"), 10**40, self.now - 1):
            with self.subTest(end=end):
                self.seed(end)
                self.assertFalse(self.rows())
                self.round()
                self.assertFalse(self.rows())
