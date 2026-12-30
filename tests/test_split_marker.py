"""A matching scan can end partway through the next marker."""
import contextlib, io, subprocess, sys
from pathlib import Path

from test_eng import Case, ROOT, eng
import loop
from store.timed import TimedRepo


class SplitMarker(Case):
    def setUp(self):
        super().setUp()
        self.path = Path(self.dir, "sample.log")

    def test_monitor_keeps_the_next_prefix_across_restart(self):
        self.path.touch()
        with contextlib.redirect_stdout(io.StringIO()):
            eng.main(["monitor", "--from", "ada", "add", "--every", "10s", "--log", str(self.path), "--match", "EDGE"])
        with eng.data() as db:
            loop.value(db, "mode", "live")
            due = TimedRepo(db).get(1)["due"]
        self.path.write_bytes(b"EDGE first\nED")
        loop.run_timed(due)
        with eng.data() as db:
            first = TimedRepo(db).get(1)
        self.assertEqual(first["count"], 1)
        self.assertIn("EDGE first", first["last"]["result"])
        with self.path.open("ab") as f:
            f.write(b"GE second\n")
        subprocess.run([sys.executable, "-B", "-c", "import eng, loop, sys; loop.run_timed(float(sys.argv[1]))",
                        str(first["due"])], cwd=Path(ROOT, "eng"), check=True, timeout=10)
        loop.run_timed(first["due"] + 10)
        with eng.data() as db:
            second = TimedRepo(db).get(1)
            self.assertEqual(len(eng.messages(db, "ada")), 2)
        self.assertEqual(second["count"], 2)
        self.assertIn("EDGE second", second["last"]["result"])

    def test_the_last_byte_of_a_complete_match_is_consumed(self):
        self.path.write_bytes(b"EDGE")
        pos, marker, _ = loop.scan_log(self.path, 0, ["EDGE"])
        self.assertEqual((pos, marker), (4, "EDGE"))
        with self.path.open("ab") as f:
            f.write(b"DGE\n")
        self.assertEqual(loop.scan_log(self.path, pos, ["EDGE"]), (8, None, None))

    def test_matching_unterminated_line_does_not_replay(self):
        self.path.write_bytes(b"EDGE first\nEDGE second")
        pos, marker, line = loop.scan_log(self.path, 0, ["EDGE"])
        self.assertEqual((marker, line), ("EDGE", "EDGE first"))
        self.assertEqual(loop.scan_log(self.path, pos, ["EDGE"])[1:], (None, None))
        with self.path.open("ab") as f:
            f.write(b" continued\n")
        self.assertEqual(loop.scan_log(self.path, pos, ["EDGE"]), (self.path.stat().st_size, None, None))

    def test_another_marker_can_start_on_the_same_line_and_split_a_character(self):
        matches = ["EDGE", "café"]
        self.path.write_bytes(b"EDGE first caf\xc3")
        pos, marker, _ = loop.scan_log(self.path, 0, matches)
        self.assertEqual(marker, "EDGE")
        with self.path.open("ab") as f:
            f.write(b"\xa9 second\n")
        self.assertEqual(loop.scan_log(self.path, pos, matches)[1:], ("café", "café second"))

    def test_replacement_with_fifo_during_open_does_not_block(self):
        self.path.write_bytes(b"EDGE\n")
        script = """
import os
import sys
from unittest.mock import patch
import loop

path = sys.argv[1]
original_open = open

def replace_at_open(file, *args, **kwargs):
    if file == path:
        os.unlink(path)
        os.mkfifo(path)
    return original_open(file, *args, **kwargs)

with patch('builtins.open', side_effect=replace_at_open):
    assert loop.scan_log(path, 0, ['EDGE']) == (0, None, None)
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], cwd=Path(ROOT, "eng"),
                       check=True, timeout=3)
