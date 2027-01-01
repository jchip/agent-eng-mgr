"""Deadlines that an adapter observes reach the local display only."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import time
import unittest
from unittest.mock import patch

from test_eng import eng      # puts the package on the path
from agents import remote_display
from agents.remote_connector import Connector
from agents.remote_session import summary, write
from views.timers import adapter_timers_part


class Deadlines(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.seen = dict(state="idle")
        driver = SimpleNamespace(actions=(), look=lambda: summary(self.seen, ["private"]))
        display = remote_display.Snapshot(dict(host="sample.example", team="Sample"),
                                          lambda data: write(self.root / remote_display.FILE, data))
        self.connector = Connector(self.root / "journal.json", dict(ada=driver), dashboard=display)
        self.addCleanup(self.connector.close)
        self.sent = []

    def row(self, **seen):
        self.seen = dict(dict(state="idle"), **seen)
        self.connector.connect(self.sent.append)
        return remote_display.member(remote_display.read(self.root)["members"]["ada"])

    def found(self, row):
        return {name: row[name] for name in remote_display.DEADLINES if name in row}

    def test_a_future_deadline_reaches_the_timers_and_not_the_wire(self):
        now = time.time()
        for name in remote_display.DEADLINES:
            with self.subTest(name=name):
                row = self.row(**{name: now + 600})
                self.assertEqual(self.found(row), {name: now + 600})
                self.assertEqual(self.found(self.row(**{name: now + 600})), {name: now + 600})
                self.assertEqual(len(adapter_timers_part(None, dict(ada=row), now)[4]), 1)
        self.assertTrue(self.sent)
        for message in self.sent:
            self.assertNotIn("timer_end", json.dumps(message))

    def test_a_far_but_real_date_is_kept(self):
        for value in (time.time() + 8 * 86400, remote_display.LAST):
            with self.subTest(value=value):
                self.assertEqual(self.found(self.row(timer_end=value)), dict(timer_end=value))

    def test_an_expired_or_bad_deadline_is_left_out(self):
        now = time.time()
        bad = (now - 1, 0, -1, True, str(now + 60), [now + 60], float("nan"), float("inf"), 10**30,
               remote_display.LAST + 1)
        for name in remote_display.DEADLINES:
            for value in bad:
                with self.subTest(name=name, value=value):
                    self.assertEqual(self.found(self.row(**{name: value})), {})

    def test_a_deadline_expires_in_a_saved_snapshot(self):
        now = time.time()
        self.row(timer_end=now + 60)
        saved = remote_display.read(self.root)["members"]["ada"]
        with patch.object(remote_display.time, "time", return_value=now + 61):
            self.assertEqual(self.found(remote_display.member(saved)), {})

    def test_a_gone_or_unreadable_member_has_none(self):
        for state in ("gone", "unreadable", "nonsense"):
            with self.subTest(state=state):
                self.assertEqual(self.found(self.row(state=state, timer_end=time.time() + 60)), {})


if __name__ == "__main__":
    unittest.main()
