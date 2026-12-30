"""Run only copies of the gate in temporary directories with a fake CLI."""
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "ticket_poll.py"


def issue(number, second=0):
    return {"project_id": "sample", "id": f"EX-{number}", "title": "private text",
            "updated_at": f"2025-01-01T00:00:{second:02d}Z"}


class Poll(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.script = self.root / "ticket_poll.py"
        shutil.copyfile(EXAMPLE, self.script)
        self.cli = self.root / "fake cli"
        self.cli.write_text(f"#!{sys.executable}\n" + """
from pathlib import Path
import sys
Path('called').touch()
assert sys.argv[1:] == ['call', 'tasks', 'tm', '--cmd=list', '--type=issue', '--proj=sample', '--limit=1000']
print(Path('response').read_text())
sys.exit(int(Path('error').exists()))
""")
        self.cli.chmod(0o700)
        self.config = self.root / "ticket_config.json"
        self.config.write_text(json.dumps(dict(cli=str(self.cli), project="sample", prefix="EX")))
        self.log = self.root / "tickets.log"
        self.state = self.root / "tickets.state.json"
        self.log.write_text("Baseline EX-1 EX-2\n")
        self.reply = self.root / "response"
        self.reply.write_text(json.dumps({"issues": [issue(3)]}))
        self.cmd = [sys.executable, "-I", str(self.script)]

    def invoke(self, *args, cwd=None):
        result = subprocess.run(self.cmd + list(args), cwd=cwd or self.root, capture_output=True, timeout=5)
        self.assertNotIn(b"private text", result.stdout + result.stderr)
        return result

    def poll(self, *issues):
        self.reply.write_text(json.dumps({"issues": issues}))
        self.assertEqual(self.invoke("poll-tickets").returncode, 0)

    def test_upgrade_then_mixed_changes_once_across_restarts(self):
        old = "Baseline EX-1 EX-2\nNew tickets EX-3 EX-10\n"
        self.log.write_text(old)
        self.poll(issue(1), issue(10), issue(3))
        self.assertEqual(self.log.read_text(), old)
        self.assertNotIn("private text", self.state.read_text())
        batch = [issue(10, 1), issue(2), issue(3, 1), issue(3, 1), issue(12), issue(4)]
        self.poll(*batch)
        expected = old + "New tickets EX-4 EX-12\nUpdated tickets EX-3 EX-10\n"
        self.assertEqual(self.log.read_text(), expected)
        self.poll(*reversed(batch))
        self.poll()
        self.poll(issue(3), issue(10), issue(4))
        self.poll(*batch)
        self.assertEqual(self.log.read_text(), expected)
        self.poll(issue(1, 1), issue(3, 2), issue(4, 1))
        self.assertEqual(self.log.read_text(), expected + "Updated tickets EX-1 EX-3 EX-4\n")
        self.assertNotIn("private text", self.state.read_text())

    def test_time_offsets_and_subsecond_edits(self):
        self.poll(issue(1))
        self.poll(dict(issue(1), updated_at="2025-01-01T01:00:00+01:00"))
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")
        self.poll(dict(issue(1), updated_at="2025-01-01T00:00:00.001Z"))
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\nUpdated tickets EX-1\n")

    def test_invalid_batch_preserves_both_files(self):
        self.poll(issue(1))
        before = self.log.read_bytes(), self.state.read_bytes()
        batch = [issue(1, 1), issue(3)]
        invalid = [dict(issue(2), updated_at=v) for v in (None, True, {}, 0, "", "private text",
                                                          "2025-02-30T00:00:00Z", "2025-01-01T00:00:00Z\n")]
        invalid += [{"id": "EX-2", "project_id": "sample"}, issue(1, 2)]
        for payload in [dict(issues=batch, truncated=True), dict(issues=batch, error="private text"),
                        dict(issues=batch, total=3), dict(issues=batch, has_more=True),
                        dict(issues=batch, ok=False), dict(issues=batch, errors=["private text"]),
                        *(dict(issues=batch + [item]) for item in invalid)]:
            with self.subTest(payload=payload):
                self.reply.write_text(json.dumps(payload))
                self.assertEqual(self.invoke("poll-tickets").returncode, 1)
                self.assertEqual((self.log.read_bytes(), self.state.read_bytes()), before)
        self.reply.write_text(json.dumps(dict(issues=batch)))
        (self.root / "error").touch()
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual((self.log.read_bytes(), self.state.read_bytes()), before)

    def test_restart_recovers_only_the_unwritten_suffix(self):
        self.poll(issue(1))
        before = self.log.read_text()
        self.poll(issue(1, 1), issue(3))
        expected = before + "New tickets EX-3\nUpdated tickets EX-1\n"
        self.assertEqual(self.log.read_text(), expected)
        for partial in ("", "New tickets EX-3\n", "New tickets EX-3\nUpdated tickets EX-"):
            # Simulate interruption after the state replacement but before the append finished.
            self.log.write_text(before + partial)
            self.reply.write_text("bad json")
            self.assertEqual(self.invoke("poll-tickets").returncode, 1)
            self.assertEqual(self.log.read_text(), before + partial)
            self.poll(issue(1, 1), issue(3))
            self.assertEqual(self.log.read_text(), expected)
        self.poll(issue(1, 1), issue(3))
        self.assertEqual(self.log.read_text(), expected)

    def test_corrupt_state_or_mismatched_log_fails_closed(self):
        self.poll(issue(3))
        before = self.log.read_bytes()
        state = self.state.read_bytes()
        for broken in (b"{", b"{}", b'{"updated": [], "offset": 1, "append": ""}'):
            self.state.write_bytes(broken)
            self.assertEqual(self.invoke("poll-tickets").returncode, 1)
            self.assertEqual((self.log.read_bytes(), self.state.read_bytes()), (before, broken))
        self.state.write_bytes(state)
        changed = before.replace(b"EX-3", b"EX-7")
        self.log.write_bytes(changed)
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual((self.log.read_bytes(), self.state.read_bytes()), (changed, state))

    def test_gate(self):
        for args in ((), ("poll",), ("poll-tickets", "more"), ("poll-tickets;other",)):
            with self.subTest(args=args):
                result = self.invoke(*args)
                self.assertEqual(result.returncode, 126)
                self.assertIn(b"expected exactly poll-tickets", result.stderr)
        other = self.root / "other"
        other.mkdir()
        result = self.invoke("poll-tickets", cwd=other)
        self.assertEqual(result.returncode, 126)
        self.assertIn(b"run from the wrapper directory", result.stderr)
        self.cmd.remove("-I")
        result = self.invoke("poll-tickets")
        self.assertEqual(result.returncode, 126)
        self.assertIn(b"run with Python -I", result.stderr)
        self.assertFalse((self.root / "called").exists())
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")

    def test_append_only_in_numeric_order(self):
        expected = self.log.read_text()
        for ids, line in [([10, 3, 1, 3], "New tickets EX-3 EX-10\n"), ([], ""),
                          ([2, 10, 3], ""), ([10, 5, 4], "New tickets EX-4 EX-5\n")]:
            self.reply.write_text(json.dumps({"issues": [issue(n) for n in ids]}))
            self.assertEqual(self.invoke("poll-tickets").returncode, 0)
            expected += line
            self.assertEqual(self.log.read_text(), expected)

    def test_bad_response_preserves_log(self):
        good = issue(3)
        bad = [None, {}, dict(good, project_id="other"), dict(good, id="XY-3"),
               dict(good, id="EX-4x"), dict(good, id="EX-4\n"), dict(good, id=4)]
        for payload in [{}, [], {"issues": {}}, {"issues": [good] * 1000},
                        {"issues": [good], "error": "failed"}, {"issues": [good], "truncated": True},
                        *({"issues": [good, item]} for item in bad)]:
            with self.subTest(payload=str(payload)[:80]):
                self.reply.write_text(json.dumps(payload))
                self.assertEqual(self.invoke("poll-tickets").returncode, 1)
                self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")
                self.assertFalse(self.state.exists())
        self.reply.write_text("not json")
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")

    def test_cli_error(self):
        (self.root / "error").touch()
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")

    def test_timeout(self):
        harness = """
import runpy
import subprocess
import sys
from unittest.mock import patch

wrapper = sys.argv.pop(1)
with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('list', 10)) as launch:
    try:
        runpy.run_path(wrapper, run_name='__main__')
    finally:
        assert launch.call_args.kwargs['timeout'] == 10
"""
        self.cmd[2:2] = ["-c", harness]
        result = self.invoke("poll-tickets")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr, b"Ticket poll failed\n")
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\n")

    def test_config_and_baseline_required(self):
        self.log.rename(self.root / "original")
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertFalse(self.log.exists())
        self.log.write_text("")
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual(self.log.read_bytes(), b"")
        self.log.write_text("Baseline EX-1\nNew tickets wrong\n")
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual(self.log.read_text(), "Baseline EX-1\nNew tickets wrong\n")
        self.log.write_text("Baseline EX-1\n")
        self.config.write_text(json.dumps(dict(cli="./fake cli", project="sample", prefix="EX")))
        self.assertEqual(self.invoke("poll-tickets").returncode, 1)
        self.assertEqual(self.log.read_text(), "Baseline EX-1\n")

    def test_empty_baseline_is_explicit(self):
        self.log.write_text("Baseline\n")
        self.assertEqual(self.invoke("poll-tickets").returncode, 0)
        self.assertEqual(self.log.read_text(), "Baseline\nNew tickets EX-3\n")

    def test_concurrent_polls(self):
        self.poll(issue(1))
        (self.root / "called").unlink()
        self.reply.write_text(json.dumps({"issues": [issue(3), issue(1, 1)]}))
        with self.log.open() as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            jobs = [subprocess.Popen(self.cmd + ["poll-tickets"], cwd=self.root) for _ in range(4)]
            for job in jobs:
                self.addCleanup(job.wait, timeout=5)
            end = time.monotonic() + 5
            while not (self.root / "called").exists():
                self.assertLess(time.monotonic(), end)
                time.sleep(0.02)
            with self.assertRaises(subprocess.TimeoutExpired):
                jobs[0].wait(timeout=0.3)
            self.assertEqual(log.read(), "Baseline EX-1 EX-2\n")
        self.assertEqual([job.wait(timeout=5) for job in jobs], [0] * len(jobs))
        self.assertEqual(self.log.read_text(), "Baseline EX-1 EX-2\nNew tickets EX-3\nUpdated tickets EX-1\n")


if __name__ == "__main__":
    unittest.main()
