"""The gRPC stream runs in its own process, which starts nothing. Temporary connector, loopback TLS, no assistant."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

from test_eng import eng
from agents import gateway_rpc, remote_grpc, remote_grpc_pipe as pipe, remote_session
from agents.claude_probe import process_started
from domain import remote

try:
    gateway_rpc._load()     # before any other import of grpc: this process runs the server and starts programs too
except eng.No:
    pass
import test_remote_grpc as base

grpc = base.grpc
# A connector that starts programs during its connection. It tells its child, what it has loaded, and then waits.
PROBING = """import json, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from agents import remote_grpc, remote_grpc_pipe
made, real = [], subprocess.Popen
class Popen(real):
    def __init__(self, *args, **kw):
        super().__init__(*args, **kw)
        made.append((self.pid, args[0]))
subprocess.Popen = Popen
def talk(stream, welcomed, deadline):
    for n in range(20):
        stream.send(dict(n=n, text=subprocess.run(["/bin/echo", str(n)], capture_output=True, text=True, timeout=5, check=True).stdout))
        while not (got := stream.read(.1)):
            if got is None: raise SystemExit("the connection ended")
        assert got[0]["n"] == n
    child = next((pid, argv) for pid, argv in made if argv[0] == sys.executable)
    print(json.dumps(dict(child=child, grpc=[name for name in sys.modules if name.split(".")[0] == "grpc"])), flush=True)
    while sys.argv[3] == "wait": time.sleep(.1)
    raise KeyboardInterrupt
root = Path(sys.argv[2])
try: remote_grpc_pipe.dialer(root, remote_grpc.settings(root))(talk, None)
except KeyboardInterrupt: pass
"""
# Each process of the test notes every program or fork that it starts.
AUDIT = """import os, sys
def hook(event, args):
    if event in ("subprocess.Popen", "os.fork", "os.forkpty", "os.posix_spawn", "os.exec", "os.system"):
        fd = os.open({file!r}, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.write(fd, f"{{os.getpid()}}\\n".encode())
        os.close(fd)
sys.addaudithook(hook)
"""


class Checks(base.ConnectorHome):
    def setUp(self):
        super().setUp()
        self.token.write_text(base.TOKEN)
        self.token.chmod(0o600)

    def test_what_is_wrong_here_is_told_before_any_child_or_binding(self):
        cfg = remote_grpc.settings(self.root)
        with patch.object(pipe.subprocess, "Popen", side_effect=AssertionError("started")), patch.object(remote_session, "bound") as bound:
            with patch.dict(sys.modules, {"grpc": None}), self.assertRaisesRegex(eng.No, "grpcio and protobuf"):
                remote_session.dial(self.root, None)
            with patch.object(pipe, "find_spec", return_value=True):
                with self.assertRaisesRegex(eng.No, "cannot load the CA"):
                    pipe.dialer(self.root, cfg)
                with patch.object(remote_grpc, "_tls"):
                    self.token.chmod(0o644)
                    with self.assertRaisesRegex(eng.No, "private bearer in grpc.token"):
                        pipe.dialer(self.root, cfg)
            bound.assert_not_called()

    def test_a_stopped_reader_can_not_hold_a_write(self):
        source, sink = os.pipe()
        self.addCleanup(os.close, source)
        self.addCleanup(os.close, sink)
        wire, began = pipe._Wire(source, sink), time.monotonic()
        with patch.object(pipe, "SEND", .2), self.assertRaisesRegex(eng.No, "stopped accepting"):
            for _ in range(3):
                wire.send(dict(text="x" * 200_000))
        self.assertLess(time.monotonic() - began, 3)


@unittest.skipUnless(grpc is not None, "needs optional grpcio and protobuf")
class Pipe(base.Grpc):
    def setUp(self):
        super().setUp()
        self.children, real = [], subprocess.Popen

        class Popen(real):
            def __init__(child, *args, **kw):
                super().__init__(*args, **kw)
                self.children.append(child)

        patched = patch.object(pipe.subprocess, "Popen", Popen)
        patched.start()
        self.addCleanup(patched.stop)

    def dial(self, talk, wait=Mock(side_effect=AssertionError("tried again"))):
        output = io.StringIO()
        try:
            with patch("sys.stderr", output):
                pipe.dialer(self.root, remote_grpc.settings(self.root))(talk, wait)
        finally:
            self.assertTrue(self.children)
            self.assertTrue(all(child.poll() is not None for child in self.children), "a child was left behind")
            self.told = output.getvalue()
            self.assertNotIn(base.TOKEN, self.told + str([child.args for child in self.children]))

    def once(self, talk):
        """One connection that may be tried again. Returns why it ended."""
        with self.assertRaises(KeyboardInterrupt):
            self.dial(talk, Mock(side_effect=KeyboardInterrupt))
        return self.told

    def follow(self, stream, _welcomed=None, deadline=lambda: None):
        while stream.read(.05) is not None:
            deadline()

    def probing(self, *args):
        self.mount(lambda requests, _context: (frame for frame in requests))
        site = self.root / "site"
        site.mkdir()
        self.log = self.root / "started.log"
        (site / "sitecustomize.py").write_text(AUDIT.format(file=str(self.log)))
        env = {name: value for name, value in os.environ.items() if not name.startswith("GRPC_")}
        owner = subprocess.Popen([sys.executable, "-c", PROBING, base.ENG, str(self.root), *args], env={**env, "PYTHONPATH": str(site)},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(owner.communicate)
        self.addCleanup(owner.kill)
        return owner

    def gone(self, pid):
        end = time.monotonic() + 8
        while process_started(pid) and time.monotonic() < end:
            time.sleep(.05)
        return not process_started(pid)

    def test_the_process_that_probes_has_no_grpc_and_the_one_with_grpc_starts_nothing(self):
        owner = self.probing("stop")
        out, err = owner.communicate(timeout=40)
        self.assertEqual((owner.returncode, err), (0, ""))
        told = json.loads(out)
        self.assertEqual(told["grpc"], [])
        self.assertNotIn(base.TOKEN, str(told["child"]))
        started = self.log.read_text().split()
        self.assertEqual(set(started), {str(owner.pid)})
        self.assertGreaterEqual(len(started), 21)
        self.assertTrue(self.gone(told["child"][0]))

    def test_the_child_ends_with_its_connector(self):
        for end in (signal.SIGKILL, signal.SIGINT):
            with self.subTest(end=end):
                owner = self.probing("wait")
                child = json.loads(owner.stdout.readline())["child"][0]
                self.assertTrue(process_started(child))
                owner.send_signal(end)
                self.assertTrue(self.gone(child))
                self.assertEqual(owner.wait(10), 0 if end == signal.SIGINT else -end)
                (self.root / "site/sitecustomize.py").unlink()
                (self.root / "site").rmdir()

    def test_fatal_answers_stop_and_others_connect_again(self):
        code = []
        def refuse(_requests, context):
            context.abort(code[-1], base.TOKEN)
        self.mount(refuse)
        for name in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            code.append(grpc.StatusCode[name])
            with self.subTest(code=name), self.assertRaisesRegex(eng.No, "gateway refused") as failure:
                self.dial(self.follow)
            self.assertNotIn(base.TOKEN, str(failure.exception))
        code.append(grpc.StatusCode.UNAVAILABLE)
        self.assertIn("the connection ended. Next try in 2 s", self.once(self.follow))

    def test_certificate_and_wire_errors_are_fatal(self):
        talk = Mock(side_effect=self.follow)
        opened = Mock(side_effect=AssertionError("opened an untrusted RPC"))
        self.mount(opened, different_ca=True)
        with self.assertRaisesRegex(eng.No, "gRPC TLS"):
            self.dial(talk)
        opened.assert_not_called()
        talk.assert_not_called()
        self.mount(lambda _requests, _context: iter((base.BytesValue(value=base.TOKEN.encode()).SerializeToString(),)))
        with self.assertRaisesRegex(eng.No, "invalid gRPC message") as failure:
            self.dial(talk)
        self.assertNotIn(base.TOKEN, str(failure.exception))

    def test_only_objects_from_the_gateway_reach_the_connector(self):
        """A list would look like the child's own line."""
        for raw in (b'["end",false,"x"]', b'["ready"]', b"[]", b"1", b'"x"', b"null", b"true"):
            got = []
            def talk(stream, _welcomed, _deadline):
                while (found := stream.read(.5)) is not None:
                    got.extend(found)
            self.mount(lambda _requests, _context: iter((base.BytesValue(value=raw).SerializeToString(),)))
            with self.subTest(raw=raw), self.assertRaisesRegex(eng.No, "invalid gRPC message"):
                self.dial(talk)
            self.assertEqual(got, [])

    def test_an_unreachable_gateway_is_tried_again_without_a_talk(self):
        self.replies["/v1/discovery"] = (503, b"", {})
        talk = Mock()
        self.assertIn("returned HTTP 503. Next try in 2 s", self.once(talk))
        talk.assert_not_called()

    def test_no_welcome_ends_the_call_and_a_welcome_resets_the_wait(self):
        cancelled = Event()
        def silent(_requests, context):
            context.add_callback(cancelled.set)
            cancelled.wait(5)
            return iter(())
        self.mount(silent)
        with patch.object(remote_grpc, "WELCOME", .5):
            self.assertIn("no answer from the central team. Next try in 2 s", self.once(self.follow))
        self.assertTrue(cancelled.wait(3))
        self.assertIn("Next try in 1 s", self.once(lambda _stream, welcomed, _deadline: welcomed()))

    def test_a_child_that_never_gets_ready_is_ended(self):
        talk = Mock()
        with patch.object(pipe, "START", -1):
            self.assertIn("did not answer in time", self.once(talk))
        talk.assert_not_called()

    def test_a_crashed_child_is_a_lost_connection(self):
        self.mount(lambda requests, _context: (frame for frame in requests))
        def talk(stream, welcomed, _deadline):
            welcomed()
            os.kill(self.children[-1].pid, signal.SIGKILL)
            self.children[-1].wait(5)
            stream.send(dict(late=True))
            self.assertIsNone(stream.read(1))
        self.assertIn("the gRPC process ended with -9. Next try in 1 s", self.once(talk))

    def test_a_stopped_child_is_killed(self):
        self.mount(lambda requests, _context: (frame for frame in requests))
        def talk(stream, _welcomed, _deadline):
            os.kill(self.children[-1].pid, signal.SIGSTOP)
            while True:
                stream.send(dict(text="x" * 60_000))
        with patch.object(pipe, "SEND", .3):
            self.assertIn("stopped accepting messages", self.once(talk))

    def test_long_messages_of_any_text_pass_while_nobody_reads(self):
        """The gateway answers with more than every buffer holds before the connector looks."""
        self.mount(lambda requests, _context: (frame for frame in requests))
        full = remote.LIMIT - 40
        texts = ["x" * full, "é" * (full // 6), "\u2028\n\ud800\x00", *("y" * 50_000 for _ in range(12))]
        got = []
        def talk(stream, _welcomed, _deadline):
            for n, text in enumerate(texts):
                stream.send(dict(n=n, text=text))
            time.sleep(1)
            end = time.monotonic() + 15
            while len(got) < len(texts) and time.monotonic() < end:
                got.extend(stream.read(.5))         # a part of a line gives nothing yet
        self.once(talk)
        self.assertEqual(got, [dict(n=n, text=text) for n, text in enumerate(texts)])

    def test_a_full_message_of_raw_utf8_is_not_made_longer(self):
        sent = dict(text="é" * (remote.LIMIT // 2 - 20))
        self.mount(lambda _requests, _context: iter((gateway_rpc.encode(json.dumps(sent, ensure_ascii=False).encode()),)))
        got = []
        def talk(stream, _welcomed, _deadline):
            while (found := stream.read(.5)) is not None:
                got.extend(found)
        self.once(talk)
        self.assertEqual(got, [sent])


for _name in dir(base.Grpc):
    if _name.startswith("test_") and _name not in vars(Pipe):
        setattr(Pipe, _name, None)      # only its own tests run here


if __name__ == "__main__":
    unittest.main()
