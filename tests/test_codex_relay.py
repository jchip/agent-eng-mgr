"""Exercise the relay with local subprocesses and temporary status paths."""
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest


RELAY = Path(__file__).resolve().parents[1] / "eng/agents/codex_relay.py"
STATE_KEY = "com.openai/codex-statusline-state"
ECHO = """
    import os
    while data := os.read(0, 1024):
        os.write(1, data)
"""


def request(snapshot, method="resources/read"):
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": method,
                       "params": {"uri": "sample://status", "other": "discard",
                                  "_meta": {STATE_KEY: snapshot, "other": "discard"}}}).encode() + b"\r\n"


class Relay(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.status = self.root / "team dir/status/sample.json"
        self.executable = self.root / "python with spaces"
        self.executable.symlink_to(sys.executable)

    def start(self, code=ECHO, *args, launcher=None):
        script = self.root / "sample child.py"
        script.write_text(textwrap.dedent(code), encoding="utf-8")
        launch = [str(RELAY)] if launcher is None else ["-c", textwrap.dedent(launcher), str(RELAY)]
        child = subprocess.Popen([sys.executable, "-u", *launch, str(self.status),
                                  str(self.executable), "-u", str(script), *args],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 cwd=self.root, env={**os.environ, "SAMPLE_VALUE": "with spaces"})

        def clean():
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()

        self.addCleanup(clean)
        return child

    def read(self, stream, length):
        result = bytearray()
        deadline = time.monotonic() + 4
        while len(result) < length:
            remaining = max(0, deadline - time.monotonic())
            self.assertTrue(select.select([stream], [], [], remaining)[0], "timed out waiting for output")
            part = os.read(stream.fileno(), length - len(result))
            self.assertTrue(part, "output closed early")
            result.extend(part)
        return bytes(result)

    def exchange(self, child, payload):
        child.stdin.write(payload)
        child.stdin.flush()
        self.assertEqual(self.read(child.stdout, len(payload)), payload)

    def finish(self, child, status=0):
        self.assertEqual(child.wait(timeout=5), status)
        for stream in (child.stdout, child.stderr):
            self.assertTrue(select.select([stream], [], [], 2)[0], "child left a stream open")
            self.assertEqual(os.read(stream.fileno(), 4096), b"")

    def wait_for_snapshot(self, value):
        deadline = time.monotonic() + 4
        while True:
            if self.status.exists() and json.loads(self.status.read_bytes()) == value:
                return
            self.assertLess(time.monotonic(), deadline, "timed out waiting for snapshot")
            time.sleep(0.01)

    def test_launch_and_streams_preserve_args_environment_cwd_and_bytes(self):
        child = self.start(textwrap.dedent(r"""
            import json, os, sys
            with open("launch marker", "ab") as marker:
                marker.write(b"started\n")
            os.write(2, b"sample diagnostic\n")
            info = [sys.argv[1:], os.environ["SAMPLE_VALUE"], os.getcwd()]
            os.write(1, json.dumps(info).encode() + b"\n")
        """) + textwrap.dedent(ECHO), "arg with spaces", "$(literal);", "")
        self.assertEqual(self.read(child.stderr, 18), b"sample diagnostic\n")
        launch = json.dumps([["arg with spaces", "$(literal);", ""], "with spaces", str(self.root)]).encode() + b"\n"
        self.assertEqual(self.read(child.stdout, len(launch)), launch)
        self.exchange(child, b"\xff invalid\0\r\n  {\"method\":\"unknown\"}\n\n")
        self.exchange(child, b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.exchange(child, b"unfinished with no newline")
        child.stdin.close()
        self.finish(child)
        self.assertEqual((self.root / "launch marker").read_bytes(), b"started\n")
        self.assertFalse(self.status.parent.exists())

    def test_only_valid_inbound_snapshots_replace_the_private_file(self):
        first = {"thread": {"id": "first"}, "extra": {"values": [1, None, "é"]}}
        second = {"thread": {"id": "second"}}
        child = self.start()
        payload = request(first)
        self.exchange(child, payload[:50])
        self.assertFalse(self.status.exists())
        self.exchange(child, payload[50:])
        self.wait_for_snapshot(first)
        self.assertEqual(stat.S_IMODE(self.status.stat().st_mode), 0o600)

        with self.status.open("rb") as original:
            self.exchange(child, request(first) + request(second))
            self.wait_for_snapshot(second)
            self.assertEqual(json.load(original), first)

        different = {"thread": {"id": "ignored"}}
        invalid = [None, False, [], {"id": "wrong level"}, {"thread": "wrong type"},
                   {"thread": {}}, {"thread": {"id": ""}}, {"thread": {"id": 42}}]
        for payload in (request(different, "unknown"), *map(request, invalid), b"null\n",
                        b'{"method":"resources/read","params":[] }\n', b"[" * 2000 + b"\n"):
            self.exchange(child, payload)
        child.stdin.close()
        self.finish(child)
        self.assertEqual(json.loads(self.status.read_bytes()), second)
        self.assertEqual(stat.S_IMODE(self.status.stat().st_mode), 0o600)
        self.assertEqual(list(self.status.parent.iterdir()), [self.status])

    def test_child_output_is_never_saved_and_large_input_survives_eof(self):
        outgoing = request({"thread": {"id": "outgoing"}})
        child = self.start(f"import os\nos.write(1, {outgoing!r})\n" + textwrap.dedent(ECHO))
        incoming = b"z" * 200000
        stdout, stderr = child.communicate(incoming, timeout=5)
        self.assertEqual((child.returncode, stdout, stderr), (0, outgoing + incoming, b""))
        self.assertFalse(self.status.parent.exists())

    def test_a_final_snapshot_is_saved_when_stdin_closes(self):
        snapshot = {"thread": {"id": "last"}, "values": ["text" * 40000]}
        child = self.start()
        payload = request(snapshot).rstrip(b"\r\n")
        stdout, stderr = child.communicate(payload, timeout=5)
        self.assertEqual((child.returncode, stdout, stderr), (0, payload, b""))
        self.assertEqual(json.loads(self.status.read_bytes()), snapshot)

    def test_mkdir_and_replace_failures_still_forward_every_byte(self):
        for blocked in (self.status.parent, self.status):
            with self.subTest(blocked=blocked.name):
                blocked.parent.mkdir(parents=True, exist_ok=True)
                if blocked == self.status:
                    blocked.mkdir()
                else:
                    blocked.touch()
                child = self.start()
                self.exchange(child, request({"thread": {"id": "first"}}))
                self.exchange(child, b"next\n")
                child.stdin.close()
                self.finish(child)
                if blocked.is_dir():
                    self.assertEqual(list(blocked.parent.iterdir()), [blocked])
                else:
                    blocked.unlink()

    def test_a_stalled_snapshot_write_cannot_stall_the_stream_or_eof(self):
        child = self.start(launcher="""
            import os, runpy, sys, threading
            from pathlib import Path
            run = runpy.run_path(sys.argv[1])["run"]
            def stalled(path, snapshot):
                os.write(2, b"writing")
                threading.Event().wait(12)
            run.__globals__["save_snapshot"] = stalled
            sys.exit(run(Path(sys.argv[2]), sys.argv[3:]))
        """)
        self.exchange(child, request({"thread": {"id": "first"}}))
        self.assertEqual(self.read(child.stderr, 7), b"writing")
        self.exchange(child, b"next\n")
        child.stdin.close()
        self.finish(child)

    def test_early_exit_is_propagated_while_input_remains_open(self):
        for code, status in (("raise SystemExit(39)", 39),
                             ("import os, signal\nos.kill(os.getpid(), signal.SIGTERM)", 143)):
            with self.subTest(status=status):
                self.finish(self.start(code), status)

    def test_sigterm_reaps_a_child_that_handles_or_ignores_it(self):
        for ignore in (False, True):
            with self.subTest(ignore=ignore):
                child = self.start("""
                    import os, signal, sys
                    def stop(*_):
                        os.write(2, b"stopped")
                        sys.exit(0)
                    signal.signal(signal.SIGTERM, signal.SIG_IGN if sys.argv[1] == "True" else stop)
                    signal.alarm(8)
                    os.write(1, f"{os.getpid():020}".encode())
                    while True:
                        signal.pause()
                """, str(ignore))
                pid = int(self.read(child.stdout, 20))
                child.terminate()
                if not ignore:
                    self.assertEqual(self.read(child.stderr, 7), b"stopped")
                self.finish(child, 143)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)

    def test_a_missing_executable_exits_without_creating_a_snapshot(self):
        child = subprocess.run([sys.executable, "-u", str(RELAY), str(self.status),
                                str(self.root / "missing executable")],
                               input=b"", capture_output=True, timeout=5)
        self.assertEqual((child.returncode, child.stdout), (127, b""))
        self.assertIn(b"missing executable", child.stderr)
        self.assertFalse(self.status.parent.exists())
