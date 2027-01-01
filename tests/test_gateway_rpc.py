"""The gRPC end of the gateway with a real TLS server and client on loopback. Skipped without grpcio and protobuf."""
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from test_eng import eng                # noqa: F401  puts eng/ on the path
from agents import gateway_rpc as rpc
from domain.errors import No

try:
    grpc, _, wrappers = rpc._load()
    BytesValue = wrappers.BytesValue
except No:
    grpc = None
OPENSSL = shutil.which("openssl")
TOKEN = "sample-token"
# The stand-in for remote-serve. It tells its process and name, then repeats each line.
CHILD = """import json, os, signal, sys, time
say = lambda **m: print(json.dumps(m), flush=True)
say(pid=os.getpid(), name=sys.argv[1], env=sorted(os.environ))
for line in sys.stdin:
    what = json.loads(line).get("do")
    if what == "text": print("/private/path", flush=True)
    elif what == "long": print('{"a":"' + "x" * 262144 + '"}', flush=True)
    elif what == "cut": print('{"a":1}', end="", flush=True); sys.exit()
    elif what == "fail": sys.exit(3)
    elif what == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN); say(ok=1)
        while True: time.sleep(1)
    else: print(line, end="", flush=True)
"""


class Access:
    """One grant, as gateway_access gives it."""
    def __init__(self):
        self.cancel, self.active, self.error = None, False, None

    @contextmanager
    def claim(self, token, cancel):
        if self.error:
            raise self.error
        if token != TOKEN:
            raise PermissionError("/private/path")
        if self.active:
            raise ConnectionError("/private/path")
        self.active, self.cancel = True, cancel
        try:
            yield "box"
        finally:
            self.active = False


class Call:
    def __init__(self, channel, metadata=(("authorization", "Bearer " + TOKEN),), timeout=20):
        self.out = queue.Queue()
        open_ = channel.stream_stream(rpc.RPC_PATH, BytesValue.SerializeToString, BytesValue.FromString)
        self.call = open_(iter(self.out.get, None), metadata=metadata, timeout=timeout)

    def send(self, **message):
        self.out.put(BytesValue(value=json.dumps(message).encode()))

    def read(self):
        return json.loads(next(self.call).value)

    def end(self):
        """The status after the last message. The text shows nothing private."""
        try:
            for _ in self.call:
                pass
        except grpc.RpcError:
            pass
        finally:
            self.out.put(None)
        assert "/" not in self.call.details(), self.call.details()
        return self.call.code().name


@unittest.skipUnless(grpc, "needs grpcio and protobuf")
class Wire(unittest.TestCase):
    def test_one_object_is_a_standard_bytes_value(self):
        for line in (b"{}", '{"a":"\u00e9"}'.encode(), b'{"a":"' + b"x" * (262143 - 8) + b'"}'):
            self.assertEqual(rpc.encode(line), BytesValue(value=line).SerializeToString())
            self.assertEqual(rpc.decode(rpc.encode(line)), line)

    def test_anything_else_is_refused(self):
        bad = [b"", b"[]", b"1", b"{", b"{}\n", b'{\r"a":1}', b' {}', b'{"a":NaN}', b'{"a":"\xff"}', b"{}{}",
               b'{"a":' + b"[" * 100000 + b"]" * 100000 + b"}", b'{"a":"' + b"x" * (262144 - 8) + b'"}']
        for line in bad:
            for work in (lambda: rpc.encode(line), lambda: rpc.decode(BytesValue(value=line).SerializeToString())):
                with self.subTest(line[:20]), self.assertRaises(ValueError):
                    work()
        good = rpc.encode(b"{}")
        for frame in (b"", b"\xff", good[:-1], good + b"\x10\x01", good + good):
            with self.subTest(frame), self.assertRaises(ValueError):
                rpc.decode(frame)


class Missing(unittest.TestCase):
    def test_loading_needs_no_package_and_serving_says_what_is_missing(self):
        code = ("import sys; sys.modules['grpc'] = None; sys.path.insert(0, sys.argv[1])\n"
                "from agents import gateway_rpc\nfrom domain.errors import No\n"
                "try: gateway_rpc.serve({}, None).__enter__()\nexcept No as error: print(error)")
        ran = subprocess.run([sys.executable, "-c", code, str(Path(rpc.__file__).parents[1])], capture_output=True, text=True, timeout=20)
        self.assertIn("grpcio and protobuf", ran.stdout, ran.stderr)
        self.assertEqual(ran.stderr, "")

    def test_the_command_is_fixed(self):
        program = str(Path(rpc.__file__).resolve().parents[1] / "eng.py")
        self.assertEqual(rpc._command("box", "/team"), [sys.executable, "-E", "-s", program, "remote-serve", "box", "--dir", "/team"])


@unittest.skipUnless(grpc and OPENSSL, "needs grpcio, protobuf and openssl")
class Serving(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.dir = Path(temp.name)
        cls.cert, cls.key = cls.dir / "cert.pem", cls.dir / "key.pem"
        subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1", "-keyout", cls.key, "-out", cls.cert],
                       check=True, capture_output=True, timeout=20)
        (cls.dir / "child.py").write_text(CHILD)

    def setUp(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.config = dict(listen="127.0.0.1:1", grpc_port=self.port, team=str(self.dir), cert=str(self.cert), key=str(self.key))
        self.access = Access()
        for change in (mock.patch.object(rpc, "GRACE", .5),
                       mock.patch.object(rpc, "_command", lambda name, team: [sys.executable, str(self.dir / "child.py"), name]),
                       mock.patch.dict(os.environ, ENG_MEMBER="someone")):
            change.start()
            self.addCleanup(change.stop)
        self.noise = []
        quiet = logging.Handler()
        quiet.emit = lambda record: self.noise.append(record.getMessage())
        logging.getLogger().addHandler(quiet)
        self.addCleanup(lambda: self.assertEqual(self.noise, []))
        self.addCleanup(logging.getLogger().removeHandler, quiet)
        self.server = rpc.serve(self.config, self.access)
        self.server.__enter__()
        self.running = True
        self.addCleanup(self.stop)
        self.channel = grpc.secure_channel(f"localhost:{self.port}", grpc.ssl_channel_credentials(self.cert.read_bytes()))
        self.addCleanup(self.channel.close)

    def stop(self):
        if self.running:
            self.running = False
            self.server.__exit__(None, None, None)

    def connected(self, **options):
        call = Call(self.channel, **options)
        self.addCleanup(call.out.put, None)
        self.addCleanup(call.call.cancel)
        return call, call.read()

    def gone(self, pid):
        """The child is reaped and its claim is free."""
        end = time.monotonic() + 8
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                if not self.access.active:
                    return
            self.assertLess(time.monotonic(), end, "the child or its claim is left")
            time.sleep(.02)

    def test_both_directions_stay_open_and_a_finished_input_ends_the_child(self):
        call, hello = self.connected()
        self.assertEqual(hello["name"], "box")
        self.assertNotIn("ENG_MEMBER", hello["env"])
        for n in range(3):
            call.send(n=n)
            self.assertEqual(call.read(), {"n": n})
        longest = {"a": "x" * (262143 - 9)}
        self.assertEqual(len(json.dumps(longest)), 262143)
        call.send(**longest)
        self.assertEqual(call.read(), longest)
        call.out.put(None)
        self.assertEqual(call.end(), "OK")
        self.gone(hello["pid"])

    def test_only_one_bearer_opens_a_stream(self):
        good = ("authorization", "Bearer " + TOKEN)
        for metadata in ((), (("authorization", "Bearer other"),), (("authorization", "Basic " + TOKEN),), (good, good), (("connector", "box"),)):
            with self.subTest(metadata):
                self.assertEqual(Call(self.channel, metadata).end(), "UNAUTHENTICATED")
        self.assertFalse(self.access.active)

    def test_a_busy_connector_is_told_to_come_again(self):
        _, hello = self.connected()
        self.assertEqual(Call(self.channel).end(), "UNAVAILABLE")
        os.kill(hello["pid"], 0)

    def test_too_many_calls_are_told_to_come_again(self):
        with mock.patch.object(rpc, "CALLS", 0):
            self.assertEqual(Call(self.channel).end(), "UNAVAILABLE")
        self.assertIsNone(self.access.cancel)

    def test_an_unexpected_error_shows_no_detail(self):
        self.access.error = KeyError("/private/path")
        self.assertEqual(Call(self.channel).end(), "INTERNAL")

    def test_revoking_ends_the_call_and_the_child(self):
        call, hello = self.connected()
        threading.Thread(target=self.access.cancel).start()
        self.assertEqual(call.end(), "CANCELLED")
        self.gone(hello["pid"])

    def test_a_lost_peer_and_a_deadline_end_a_stubborn_child(self):
        call, hello = self.connected()
        call.send(do="stubborn")
        call.read()
        call.call.cancel()
        self.assertTrue(self.access.active)        # claimed until the child has ended
        self.gone(hello["pid"])
        call, hello = self.connected(timeout=1.5)
        self.assertEqual(call.end(), "DEADLINE_EXCEEDED")
        self.gone(hello["pid"])

    def test_a_lost_peer_ends_a_child_that_reads_no_more(self):
        call, hello = self.connected()
        call.send(do="stubborn")
        call.read()
        for _ in range(4):
            call.send(a="x" * 200000)
        time.sleep(.3)      # the pipe is full, so the server waits for the child
        call.call.cancel()
        self.gone(hello["pid"])

    def test_a_peer_that_leaves_while_a_revoked_child_ends_changes_nothing(self):
        call, hello = self.connected()
        call.send(do="stubborn")
        call.read()
        self.access.cancel()
        time.sleep(.2)
        call.call.cancel()
        self.gone(hello["pid"])

    def test_the_server_can_end_while_a_child_is_still_ending(self):
        call, hello = self.connected()
        call.send(do="stubborn")
        call.read()
        call.call.cancel()
        time.sleep(.2)
        self.stop()
        with self.assertRaises(ProcessLookupError):
            os.kill(hello["pid"], 0)
        self.assertFalse(self.access.active)

    def test_bad_messages_end_the_call(self):
        call, hello = self.connected()
        call.out.put(BytesValue(value=b"[]"))
        self.assertEqual(call.end(), "INVALID_ARGUMENT")
        self.gone(hello["pid"])
        call, hello = self.connected()
        call.out.put(BytesValue(value=b"x" * 300000))
        self.assertEqual(call.end(), "RESOURCE_EXHAUSTED")
        self.gone(hello["pid"])
        for what, code in dict(text="INTERNAL", long="INTERNAL", cut="INTERNAL", fail="UNAVAILABLE").items():
            with self.subTest(what):
                call, hello = self.connected()
                call.send(do=what)
                self.assertEqual(call.end(), code)
                self.gone(hello["pid"])

    def test_the_end_of_the_server_ends_every_child(self):
        call, hello = self.connected()
        call.send(do="stubborn")
        call.read()
        began = time.monotonic()
        self.stop()
        self.assertLess(time.monotonic() - began, 5)
        with self.assertRaises(ProcessLookupError):
            os.kill(hello["pid"], 0)
        self.assertFalse(self.access.active)
        self.assertIn(call.end(), ("CANCELLED", "UNAVAILABLE"))

    def test_no_plaintext_no_other_authority_and_no_shared_port(self):
        with grpc.insecure_channel(f"localhost:{self.port}") as channel:
            self.assertEqual(Call(channel, timeout=3).end(), "UNAVAILABLE")
        with grpc.secure_channel(f"localhost:{self.port}", grpc.ssl_channel_credentials()) as channel:
            self.assertEqual(Call(channel, timeout=3).end(), "UNAVAILABLE")
        for change in ({}, dict(key=str(self.cert)), dict(cert="/missing")):
            config = {**self.config, **({"grpc_port": self.port} if not change else change)}
            with self.subTest(change), self.assertRaisesRegex(No, "cannot serve gRPC"):
                with rpc.serve(config, self.access):
                    pass


if __name__ == "__main__":
    unittest.main()
