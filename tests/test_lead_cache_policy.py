"""Cache-alert timing, independent of a live team or terminal."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from engine.lead_cache_policy import alert_due


class LeadCachePolicy(unittest.TestCase):
    def test_default_window_and_expiry(self):
        for now, expected in [(1199, False), (1200, True), (1799, True), (1800, False)]:
            self.assertEqual(alert_due(0, now, None, "idle", True, False), expected)

    def test_shorter_lifetime_scales_margin(self):
        self.assertFalse(alert_due(0, 399, 10, "idle", True, False))
        self.assertTrue(alert_due(0, 400, 10, "idle", True, False))
        self.assertFalse(alert_due(0, 600, 10, "idle", True, False))

    def test_earlier_observed_expiry_is_due_at_startup(self):
        self.assertTrue(alert_due(1000, 1000, None, "idle", True, False, 1050))
        self.assertFalse(alert_due(1000, 1050, None, "idle", True, False, 1050))

    def test_requires_idle_nonempty_and_unalerted(self):
        for state, nonempty, alerted in [("busy", True, False), ("waiting", True, False),
                                         ("idle", False, False), ("idle", True, True)]:
            self.assertFalse(alert_due(0, 1200, None, state, nonempty, alerted))

    def test_invalid_clock_or_lifetime_fails_closed(self):
        for start, now, ttl in [(100, 99, None), (0, 100, 0), (0, 100, -1)]:
            self.assertFalse(alert_due(start, now, ttl, "idle", True, False))


if __name__ == "__main__":
    unittest.main()
