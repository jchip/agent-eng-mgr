"""Optional status-line data requires evidence for every matching transcript."""

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_claude_idle_effort import cache_data, write_cache
import loop


class ClaudeObservation(unittest.TestCase):
    def test_missing_stat_keeps_transcript_read_and_blocks_older_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            old = Path(folder, "sample.jsonl")
            old.touch()
            write_cache(old, cache_data(old))
            current = str(Path(folder, "other", old.name))
            with patch("loop.sessions", return_value=[("%1", 0, {"sessionId": old.stem})]), \
                 patch("loop.glob.glob", return_value=[str(old), current]), \
                 patch("loop.os.path.getmtime", side_effect=[10, 20]), \
                 patch("loop.last_step", side_effect=[{}, {"used": 42}]):
                reading = loop.claude("%1", None)
            self.assertEqual((reading["used"], reading["wrote"]), (42, 20))
            self.assertNotIn("model", reading)
            self.assertNotIn("effort", reading)
