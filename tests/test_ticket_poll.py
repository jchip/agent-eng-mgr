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


def issue(number, second=0, status="open"):
    return {"project_id": "sample", "id": f"EX-{number}", "title": "private text",
            "status": status, "updated_at": f"2025-01-01T00:00:{second:02d}Z"}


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
with Path('called').open('ab') as calls:
    calls.write(b'1')
assert sys.argv[1:] == ['call', 'tasks', 'tm', '--cmd=list', '--type=issue', '--proj=sample', '--limit=1000']
assert not sys.stdin.read()
print(Path('response').read_text())
if Path('error').exists():
    sys.exit('private text')
""")
        self.cli.chmod(0o700)
        self.config = self.root / "ticket_config.json"
        self.config.write_text(json.dumps(dict(cli=str(self.cli), project="sample", prefix="EX")))
        self.state = self.root / "tickets.state.json"
        self.calls = self.root / "called"
        self.reply = self.root / "response"
        self.reply.write_text(json.dumps({"issues": [issue(3)]}))
        self.cmd = [sys.executable, "-I", str(self.script)]

    def invoke(self, *args, cwd=None):
        result = subprocess.run(self.cmd + list(args), cwd=cwd or self.root, input=b"ignored input",
                                capture_output=True, timeout=5)
        self.assertNotIn(b"private text", result.stdout + result.stderr)
        self.assertEqual(result.stderr, b"")
        return result

    def poll(self, *issues, output=b""):
        self.reply.write_text(json.dumps({"issues": issues}))
        count = self.calls.stat().st_size if self.calls.exists() else 0
        result = self.invoke("poll-tickets")
        self.assertEqual((result.returncode, result.stdout), (0, output))
        self.assertEqual(self.calls.stat().st_size, count + 1)

    def assert_failed(self):
        result = self.invoke("poll-tickets")
        self.assertEqual((result.returncode, result.stdout), (1, b"Ticket poll failed\n"))

    def test_new_and_edited_ids_are_reported_once_in_one_line(self):
        self.poll(issue(1), issue(2), issue(10), output=b"Ticket poll EX-1 EX-2 EX-10\n")
        batch = [issue(10, 1), issue(2), issue(1, 1), issue(1, 1), issue(12), issue(4)]
        self.poll(*batch, output=b"Ticket poll EX-1 EX-4 EX-10 EX-12\n")
        self.poll(*reversed(batch))
        self.poll()
        self.poll(issue(1), issue(10), issue(4))
        self.poll(*batch)
        self.assertEqual(set(json.loads(self.state.read_bytes())["updated"]), {"EX-1", "EX-2", "EX-4", "EX-10", "EX-12"})
        self.assertNotIn(b"private text", self.state.read_bytes())

    def test_closed_changes_are_quiet_and_reopening_is_reported(self):
        self.poll(issue(1), issue(2, status="closed"), output=b"Ticket poll EX-1\n")
        self.poll(issue(1, 1, "closed"), issue(2, 1, "closed"))
        self.assertEqual(json.loads(self.state.read_bytes())["updated"],
                         {key: "2025-01-01T00:00:01.000000000Z" for key in ("EX-1", "EX-2")})
        self.poll(issue(1), issue(2))
        self.poll(issue(1, 2), issue(2, 2), issue(3, 2, "closed"), output=b"Ticket poll EX-1 EX-2\n")
        self.poll(issue(1, 2), issue(2, 2), issue(3, 2, "closed"))

    def test_legacy_state_is_migrated_without_replaying_its_append(self):
        times = {key: "2025-01-01T00:00:00.000000000Z" for key in ("EX-1", "EX-99")}
        self.state.write_text(json.dumps(dict(updated=times, offset=321, append="New tickets EX-99\n")))
        self.poll(issue(1), issue(99))
        self.assertEqual(json.loads(self.state.read_bytes()), {"updated": times})
        self.poll(issue(1, 1), issue(99), issue(3), output=b"Ticket poll EX-1 EX-3\n")
        self.poll(issue(1, 1), issue(99), issue(3))
        self.assertFalse((self.root / "tickets.log").exists())

    def test_legacy_log_is_ignored(self):
        log = self.root / "tickets.log"
        log.mkdir()
        self.poll(issue(3), output=b"Ticket poll EX-3\n")
        self.poll(issue(3))
        self.assertEqual(list(log.iterdir()), [])

    def test_time_offsets_and_subsecond_edits_replace_state_atomically(self):
        self.poll(issue(1), output=b"Ticket poll EX-1\n")
        previous = self.state.read_bytes()
        self.poll(dict(issue(1), updated_at="2025-01-01T01:00:00+01:00"))
        self.assertEqual(self.state.read_bytes(), previous)
        with self.state.open("rb") as original:
            self.poll(dict(issue(1), updated_at="2025-01-01T00:00:00.000000001Z"), output=b"Ticket poll EX-1\n")
            self.assertEqual(original.read(), previous)
        self.poll(dict(issue(1), updated_at="2025-01-01T00:00:00.000000002"), output=b"Ticket poll EX-1\n")

    def test_failures_preserve_state_and_emit_only_the_marker(self):
        self.poll(issue(1), output=b"Ticket poll EX-1\n")
        before = self.state.read_bytes()
        batch = [issue(1, 1), issue(3)]
        invalid = [dict(issue(2), updated_at=v) for v in (None, True, {}, 0, "", "private text",
                                                          "2025-02-30T00:00:00Z", "2025-01-01T00:00:00Z\n")]
        invalid += [None, {}, dict(issue(2), project_id="other"), dict(issue(2), id="XY-2"),
                    dict(issue(2), id="EX-2\n"), dict(issue(2), id=2), issue(1, 2), issue(1, 1, "closed"),
                    dict(issue(2), status=" "), dict(issue(2), status=[]),
                    {key: val for key, val in issue(2).items() if key != "status"}]
        for payload in [{}, [], dict(issues={}), dict(issues=[issue(1)] * 1000),
                        dict(issues=batch, truncated=True), dict(issues=batch, error="private text"),
                        dict(issues=batch, total=3), dict(issues=[issue(1, 1)], total=True),
                        dict(issues=batch, has_more=True), dict(issues=batch, ok=False),
                        dict(issues=batch, errors=["private text"]),
                        *(dict(issues=batch + [item]) for item in invalid)]:
            with self.subTest(payload=str(payload)[:80]):
                self.reply.write_text(json.dumps(payload))
                self.assert_failed()
                self.assertEqual(self.state.read_bytes(), before)
        for text in ("bad json", "[" * 2000):
            self.reply.write_text(text)
            self.assert_failed()
            self.assertEqual(self.state.read_bytes(), before)
        self.reply.write_text(json.dumps(dict(issues=batch)))
        (self.root / "error").touch()
        self.assert_failed()
        self.assertEqual(self.state.read_bytes(), before)

    def test_corrupt_state_fails_closed(self):
        for broken in (b"{", b"{}", b'{"updated": [], "offset": 1, "append": ""}',
                       b'{"updated": {"EX-1": "bad timestamp"}}',
                       b'{"updated": {"OTHER-1": "2025-01-01T00:00:00.000000000Z"}}',
                       b'{"updated": {}, "offset": -1, "append": ""}'):
            self.state.write_bytes(broken)
            self.assert_failed()
            self.assertEqual(self.state.read_bytes(), broken)

    def test_gate_refuses_before_calling_cli(self):
        for args in ((), ("poll",), ("poll-tickets", "more"), ("poll-tickets;other",)):
            with self.subTest(args=args):
                result = self.invoke(*args)
                self.assertEqual(result.returncode, 126)
                self.assertEqual(result.stdout, b"Ticket poll refused (expected exactly poll-tickets)\n")
        other = self.root / "other"
        other.mkdir()
        result = self.invoke("poll-tickets", cwd=other)
        self.assertEqual(result.returncode, 126)
        self.assertEqual(result.stdout, b"Ticket poll refused (run from the wrapper directory)\n")
        self.cmd.remove("-I")
        result = self.invoke("poll-tickets")
        self.assertEqual(result.returncode, 126)
        self.assertEqual(result.stdout, b"Ticket poll refused (run with Python -I)\n")
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.state.exists())

    def test_config_required_and_invalid_values_do_not_call_cli(self):
        self.config.unlink()
        self.assert_failed()
        config = dict(cli=str(self.cli), project="sample", prefix="EX")
        for change in [dict(cli="./fake cli"), dict(project=" "), dict(prefix="EX\n"), dict(cli=None)]:
            self.config.write_text(json.dumps({**config, **change}))
            self.assert_failed()
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.state.exists())

    def test_timeout(self):
        harness = """
import runpy
import subprocess
import sys
from unittest.mock import patch

wrapper = sys.argv.pop(1)
with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('private text', 10)) as launch:
    try:
        runpy.run_path(wrapper, run_name='__main__')
    finally:
        assert launch.call_count == 1 and launch.call_args.kwargs['timeout'] == 10
"""
        self.cmd[2:2] = ["-c", harness]
        self.assert_failed()
        self.assertFalse(self.state.exists())

    def test_failed_state_replacement_does_not_report_changes(self):
        self.poll(issue(1), output=b"Ticket poll EX-1\n")
        before = self.state.read_bytes()
        self.reply.write_text(json.dumps({"issues": [issue(1, 1)]}))
        self.cmd[2:2] = ["-c", """
import runpy
import sys
from unittest.mock import patch

with patch('pathlib.Path.replace', side_effect=OSError('private text')):
    runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""]
        self.assert_failed()
        self.assertEqual(self.state.read_bytes(), before)

    def test_concurrent_polls_report_each_change_once(self):
        self.poll(issue(1), output=b"Ticket poll EX-1\n")
        previous = self.state.read_bytes()
        self.calls.unlink()
        self.reply.write_text(json.dumps({"issues": [issue(3), issue(1, 1)]}))
        with self.state.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            jobs = [subprocess.Popen(self.cmd + ["poll-tickets"], cwd=self.root, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(4)]
            for job in jobs:
                self.addCleanup(job.__exit__, None, None, None)
            end = time.monotonic() + 4
            while not self.calls.exists() or self.calls.stat().st_size < len(jobs):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.01)
            with self.assertRaises(subprocess.TimeoutExpired):
                jobs[0].wait(timeout=0.2)
            self.assertEqual(self.state.read_bytes(), previous)
        results = [job.communicate(timeout=5) for job in jobs]
        self.assertEqual([job.returncode for job in jobs], [0] * len(jobs))
        self.assertCountEqual(results, [(b"Ticket poll EX-1 EX-3\n", b""), *([(b"", b"")] * 3)])
        self.assertEqual(self.calls.read_bytes(), b"1111")


if __name__ == "__main__":
    unittest.main()
