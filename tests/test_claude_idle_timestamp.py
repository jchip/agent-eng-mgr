"""An idle Claude record with a damaged time is unreadable."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import claude_probe

MISSING = object()
MALFORMED = ("x", "5000", "", True, False, [], [5000], {}, -1, -0.5, float("nan"), float("inf"), float("-inf"), 10 ** 400)


class IdleTimestamp(unittest.TestCase):
    def probe(self, updated, status="idle"):
        record = {"pid": 7, "sessionId": "one", "status": status}
        if updated is not MISSING:
            record["statusUpdatedAt"] = updated
        with patch("agents.claude_probe.glob.glob", return_value=[]), \
                patch("agents.claude_probe.transcripts_readable", return_value=True):
            got = claude_probe.claude(lambda _: [("%1", 0, record)], lambda *_: None, lambda *_: {}, "%1", None)
        return got

    def test_a_malformed_time_makes_idle_unreadable(self):
        for updated in MALFORMED:
            with self.subTest(updated=str(updated)[:20]):
                got = self.probe(updated)
                self.assertEqual((got["state"], got["since"]), ("unreadable", None))
                self.assertNotIn("user_prompt", got)        # no claim of a fresh session either

    def test_missing_and_valid_times_stay_idle(self):
        for updated, since in ((MISSING, None), (None, None), (0, None), (0.0, None), (5000, 5.0), (1500.0, 1.5)):
            with self.subTest(updated=updated):
                got = self.probe(updated)
                self.assertEqual((got["state"], got["since"]), ("idle", since))

    def test_other_states_keep_their_name(self):
        for status, state in (("busy", "busy"), ("waiting", "waiting"), ("shell", "shell"), (None, "unknown")):
            for updated in MALFORMED:
                with self.subTest(status=status, updated=str(updated)[:20]):
                    got = self.probe(updated, status)
                    self.assertEqual((got["state"], got["since"]), (state, None))


if __name__ == "__main__":
    unittest.main()
