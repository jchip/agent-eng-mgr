"""Synthetic check plugin rows and timer compatibility."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from views.navigation import Navigation
from views.plugins import plugins_part
from views.timers import timers_part


def text(row):
    return "".join(part for part, _ in row)


def snapshot(checks=(), state=None):
    return {"checks": list(checks), "check_state": state or {}, "states": {}, "called": {},
            "tasks": [], "timed": [], "untils": {}}


class PluginRows(unittest.TestCase):
    def test_empty_and_non_check_sources(self):
        s = snapshot()
        s["timed"] = [{"id": 1, "kind": "Monitor", "name": "sample", "owner": "member", "due": 0,
                       "status": "active", "details": []}]
        part = plugins_part(s, 120)
        self.assertEqual(part[1], "Plugins")
        self.assertTrue(part[3])
        self.assertEqual(part[4], [])
        self.assertEqual(timers_part(s, 120)[4][0].key, ("timed", 1))

    def test_status_timing_history_and_space_details(self):
        checks = [{"name": "check-a", "run": ["tool", "two words"], "every": 60, "timeout": 10},
                  {"name": "check-b", "run": ["tool"], "enabled": False},
                  {"name": "check-c", "run": ["tool"]}]
        history = [{"at": 90 + i, "ok": i % 2 == 0, "summary": f"result-{i}"} for i in range(6)]
        state = {"check-a": {"last_run": 100, "ok_at": 100, "err_seq": None, "history": history},
                 "check-b": {"last_run": 90, "ok_at": 80, "err_seq": 2}}
        part = plugins_part(snapshot(checks, state), 120)
        rows = part[4]
        self.assertEqual([r.key for r in rows], [("check", "check-a"), ("check", "check-b"), ("check", "check-c")])
        self.assertIn("enabled", text(rows[0]))
        self.assertIn("error", text(rows[0]))
        self.assertIn("result-5", text(rows[0]))
        self.assertIn("last 20s ago", text(rows[0]))
        self.assertIn("next in 40s", text(rows[0]))
        self.assertIn("disabled", text(rows[1]))
        self.assertIn("next disabled", text(rows[1]))
        self.assertIn("error", text(rows[1]))
        self.assertIn("pending", text(rows[2]))
        self.assertIn("last never", text(rows[2]))
        self.assertIn("next due", text(rows[2]))
        nav = Navigation()
        nav.bind([part])
        nav.keys(b" ")
        self.assertIs(nav.popup, rows[0])
        details = "\n".join(nav.popup.details)
        for expected in ("tool", "two words", "60s", "10s", "result-5", "result-4", "Last", "Next"):
            self.assertIn(expected, details)
        self.assertLess(details.index("result-5", details.index("result-5") + 1), details.index("result-4"))
        self.assertNotIn("result-0", details)
        nav.keys(b" ")
        self.assertIsNone(nav.popup)

    def test_legacy_state_and_terminal_controls(self):
        checks = [{"name": "check\x1b[31ma", "run": ["tool", "argument\x1b[2J"]},
                  {"name": "check-b", "run": ["tool"]}, {"name": "check-c", "run": ["tool"]}]
        state = {checks[0]["name"]: {"last_run": 100, "ok_at": 90, "err_seq": 1},
                 "check-b": {"last_run": 100, "ok_at": 100, "err_seq": None},
                 "check-c": {"history": [{"at": 100, "ok": False, "summary": "bad\x1b[2J"}]}}
        rows = plugins_part(snapshot(checks, state), 120)[4]
        self.assertIn("error", text(rows[0]))
        self.assertIn("ok", text(rows[1]))
        for r in rows:
            for value in (text(r), r.title, *r.details):
                self.assertNotIn("\x1b", value)

    def test_timers_skip_disabled_checks_only(self):
        checks = [{"name": "enabled", "run": ["tool"]},
                  {"name": "disabled", "run": ["tool"], "enabled": False}]
        s = snapshot(checks)
        s["timed"] = [{"id": 9, "kind": "Monitor", "name": "watch", "owner": "member", "due": 0,
                       "status": "active", "details": []}]
        keys = [r.key for r in timers_part(s, 120)[4]]
        self.assertIn(("check", "enabled"), keys)
        self.assertNotIn(("check", "disabled"), keys)
        self.assertIn(("timed", 9), keys)

    def test_epoch_is_a_real_observation_time(self):
        s = snapshot([{"name": "check-a", "run": ["tool"]}],
                     {"check-a": {"last_run": 0, "ok_at": 0,
                                  "history": [{"at": 0, "ok": True, "summary": "ok"}]}})
        item = plugins_part(s, 10)[4][0]
        self.assertIn("last 10s ago", text(item))
        self.assertIn("next in 50s", text(item))
        self.assertFalse(any(value == "Last run   now" for value in item.details))
