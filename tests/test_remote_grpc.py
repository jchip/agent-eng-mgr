"""HTTPS enrollment and the in-process gRPC client, using a temporary connector."""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
from threading import Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_eng import eng
from agents import gateway_rpc, remote_grpc, remote_session

try:
    import grpc
    from google.protobuf.wrappers_pb2 import BytesValue
except ImportError:
    grpc = None

OPENSSL = shutil.which("openssl")
ENG = str(Path(eng.__file__).resolve().parent)
INVITE, TOKEN = "example-invitation-for-the-connector", "example-credential-for-the-connector"


class ConnectorHome(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.ca = self.root / "ca.pem"
        self.invite = self.root / "grpc.invite"
        self.token = self.root / "grpc.token"
        self.config = self.root / "grpc.json"
        self.invite.write_text(INVITE + "\n")
        self.invite.chmod(0o600)
        self.ca.touch()
        self.configure("https://localhost")

    def configure(self, url, **change):
        self.config.write_text(json.dumps(dict(url=url, ca=str(self.ca), team="example", connector="box") | change))


class Transport(ConnectorHome):
    def test_only_an_https_origin_and_the_expected_settings_are_accepted(self):
        for url in ("http://localhost", "https://localhost/path", "https://localhost?x", "https://localhost#",
                    "https://person@localhost", "https://localhost:0", "https://localhost:99999", "https:// local"):
            with self.subTest(url=url), self.assertRaisesRegex(eng.No, "HTTPS origin"):
                self.configure(url)
                remote_grpc.settings(self.root)
        for change in (dict(extra=TOKEN), dict(ca="ca.pem"), dict(connector="other box"), dict(team="")):
            with self.subTest(change=list(change)), self.assertRaises(eng.No) as error:
                self.configure("https://localhost", **change)
                remote_grpc.settings(self.root)
            self.assertNotIn(TOKEN, str(error.exception))
        self.configure("https://[::1]:8443/")
        self.assertEqual(remote_grpc.settings(self.root)["host"], "::1")

    def test_both_transports_are_refused_before_reading_session_bindings(self):
        (self.root / "ssh.json").symlink_to("absent")
        with patch.object(remote_session, "bound") as bind, self.assertRaisesRegex(eng.No, "choose either"):
            remote_session.dial(self.root, None)
        bind.assert_not_called()
        with self.assertRaisesRegex(eng.No, "choose either"):
            remote_session.register(self.root)

    def test_rejects_a_connector_home_readable_by_others(self):
        self.root.chmod(0o755)
        started = AssertionError("started in a public connector directory")
        with patch.object(remote_grpc, "settings", side_effect=started), patch.object(remote_grpc, "_register", side_effect=started):
            for entry in (lambda: remote_session.dial(self.root, None), lambda: remote_session.register(self.root)):
                with self.assertRaisesRegex(eng.No, "private connector directory"):
                    entry()

    def test_concurrent_registrations_cannot_rotate_the_token_out_of_order(self):
        fd = os.open(self.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(remote_grpc, "_register") as enroll:
                with self.assertRaisesRegex(eng.No, "registration is in progress"):
                    remote_session.register(self.root)
                enroll.assert_not_called()
        finally:
            os.close(fd)

    def test_missing_optional_packages_are_reported_before_binding_members(self):
        with patch.dict(sys.modules, {"grpc": None}), patch.object(remote_session, "bound") as bound:
            with self.assertRaisesRegex(eng.No, "grpcio and protobuf"):
                remote_session.dial(self.root, None)
        bound.assert_not_called()

    def test_grpc_gets_its_defaults_before_its_import_and_keeps_explicit_ones(self):
        """In a cold process. This stand-in for grpc tells what is set when it is imported."""
        for name, text in (("grpc/__init__.py", "import os\nprint([os.environ.get('GRPC_' + k) for k in ('ENABLE_FORK_SUPPORT', 'VERBOSITY')])"),
                           ("google/__init__.py", ""), ("google/protobuf/__init__.py", ""), ("google/protobuf/wrappers_pb2.py", ""),
                           ("google/protobuf/message.py", "DecodeError = ValueError")):
            file = self.root / "packages" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text + "\n")
        self.token.write_text(TOKEN)
        self.token.chmod(0o600)
        code = ("import sys; sys.path[:0] = sys.argv[1:3]\nfrom pathlib import Path\nfrom agents import remote_grpc\n"
                "root = Path(sys.argv[3])\nremote_grpc.dialer(root, remote_grpc.settings(root))")
        plain = {name: value for name, value in os.environ.items() if not name.startswith("GRPC_")}
        for more, seen in (({}, ["0", "ERROR"]), (dict(GRPC_ENABLE_FORK_SUPPORT="1", GRPC_VERBOSITY="INFO"), ["1", "INFO"])):
            ran = subprocess.run([sys.executable, "-c", code, str(self.root / "packages"), ENG, str(self.root)],
                                 env={**plain, **more}, close_fds=False,    # spawned without a fork: other tests here use grpc
                                 capture_output=True, text=True, timeout=20)
            self.assertEqual((ran.stdout, ran.stderr), (f"{seen}\n", ""))


@unittest.skipUnless(OPENSSL, "needs openssl for a temporary TLS certificate")
class TLSHome(ConnectorHome):
    @classmethod
    def setUpClass(cls):
        certs = tempfile.TemporaryDirectory()
        cls.addClassCleanup(certs.cleanup)
        cls.cert, cls.key = cls.certificate(Path(certs.name), "local")
        cls.other_cert, cls.other_key = cls.certificate(Path(certs.name), "other")

    @staticmethod
    def certificate(root, name):
        cert, key = (root / f"{name}.{ext}" for ext in ("pem", "key"))
        cfg = root / "openssl.cnf"
        cfg.write_text("[req]\ndistinguished_name = dn\nx509_extensions = names\n[dn]\n[names]\nsubjectAltName = DNS:localhost\n")
        subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-config", str(cfg), "-keyout", str(key), "-out", str(cert)],
                       check=True, capture_output=True, timeout=10)
        return cert, key

    def setUp(self):
        super().setUp()
        self.ca.write_bytes(self.cert.read_bytes())
        self.requests = []
        self.replies = {"/v1/discovery": (200, json.dumps(remote_grpc.DISCOVERY | {"grpc_port": 8444}).encode(), {}),
                        "/v1/register": (200, json.dumps(dict(token=TOKEN)).encode(), {})}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def respond(self):
                self.connection.settimeout(2)
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner.requests.append((self.command, self.path, self.headers.get("Authorization"), data))
                status, body, headers = owner.replies.get(self.path, (404, b"", {}))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = respond

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert), str(self.key))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .05})
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.url = f"https://localhost:{server.server_port}"
        self.configure(self.url)


class Enrollment(TLSHome):
    def test_cli_discovers_then_registers_with_only_the_fixed_origin_and_writes_private_token(self):
        self.token.symlink_to(self.ca)
        before = self.ca.read_bytes()
        env = dict(HOME=str(self.root), PATH=os.defpath, https_proxy="http://127.0.0.1:1")
        result = subprocess.run([sys.executable, "-B", eng.__file__, "remote-register", str(self.root)],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(INVITE, result.stdout + result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        discovery, register = self.requests
        self.assertEqual(discovery, ("GET", "/v1/discovery", None, b""))
        self.assertEqual(register[:3], ("POST", "/v1/register", f"Bearer {INVITE}"))
        self.assertEqual(json.loads(register[3]), dict(team="example", connector="box"))
        self.assertEqual(self.token.read_text(), TOKEN)
        self.assertEqual(self.token.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.token.is_symlink())
        self.assertEqual(self.ca.read_bytes(), before)

    def test_verifies_the_hostname_and_ca_before_sending_anything(self):
        self.configure(self.url.replace("localhost", "127.0.0.1"))
        with self.assertRaisesRegex(eng.No, "TLS verification"):
            remote_session.register(self.root)
        self.configure(self.url)
        self.ca.write_text("not a CA")
        with self.assertRaisesRegex(eng.No, "cannot load the CA"):
            remote_session.register(self.root)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.token.exists())

    def test_refuses_readable_or_symlinked_invites(self):
        self.invite.chmod(0o644)
        with self.assertRaisesRegex(eng.No, "private bearer"):
            remote_session.register(self.root)
        other = self.invite.rename(self.root / "other")
        other.chmod(0o600)
        self.invite.symlink_to(other)
        with self.assertRaisesRegex(eng.No, "private bearer"):
            remote_session.register(self.root)
        self.assertEqual(self.requests, [])

    def test_does_not_follow_redirects_or_change_tokens_on_failure(self):
        self.token.write_text("old-credential")
        self.replies["/v1/discovery"] = (301, b"", {"Location": self.url + "/elsewhere"})
        with self.assertRaisesRegex(eng.No, "HTTP 301"):
            remote_session.register(self.root)
        self.assertEqual([r[1] for r in self.requests], ["/v1/discovery"])
        self.replies["/v1/discovery"] = (200, json.dumps(remote_grpc.DISCOVERY | {"grpc_port": 8444}).encode(), {})
        self.replies["/v1/register"] = (307, INVITE.encode(), {"Location": self.url + "/elsewhere"})
        with self.assertRaisesRegex(eng.No, "HTTP 307") as error:
            remote_session.register(self.root)
        self.assertNotIn(INVITE, str(error.exception))
        self.assertEqual([r[1] for r in self.requests], ["/v1/discovery", "/v1/discovery", "/v1/register"])
        self.assertEqual(self.token.read_text(), "old-credential")

    def test_bounds_and_validates_discovery_before_sending_the_invite(self):
        valid = json.dumps(remote_grpc.DISCOVERY | {"grpc_port": 8444}).encode()
        for raw, error in ((valid + b" " * remote_grpc.LIMIT, "too large"),
                           (json.dumps(remote_grpc.DISCOVERY | {"grpc_port": 8444, "register": "/elsewhere"}).encode(), "unsupported")):
            self.replies["/v1/discovery"] = (200, raw, {})
            with self.assertRaisesRegex(eng.No, error):
                remote_session.register(self.root)
        self.assertEqual([r[1] for r in self.requests], ["/v1/discovery", "/v1/discovery"])
        self.assertFalse(self.token.exists())

    def test_a_malformed_token_does_not_replace_the_previous_one(self):
        self.token.write_text(TOKEN)
        for payload in (dict(token="too-short"), dict(token=TOKEN, secret=INVITE)):
            self.replies["/v1/register"] = (200, json.dumps(payload).encode(), {})
            with self.assertRaisesRegex(eng.No, "invalid gateway registration response") as failure:
                remote_session.register(self.root)
            self.assertNotIn(INVITE, str(failure.exception))
            self.assertEqual(self.token.read_text(), TOKEN)

    def test_discovery_rejects_missing_invalid_or_peer_selected_addresses(self):
        admin = int(self.url.rsplit(":", 1)[1])
        for change in ({}, {"grpc_port": 0}, {"grpc_port": 65536}, {"grpc_port": True}, {"grpc_port": admin},
                       {"grpc_port": "8444"}, {"grpc_port": 8444, "grpc_host": "sample.example"}):
            with self.subTest(change=change):
                self.replies["/v1/discovery"] = (200, json.dumps(remote_grpc.DISCOVERY | change).encode(), {})
                with self.assertRaisesRegex(eng.No, "gateway discovery"):
                    remote_session.register(self.root)
        self.assertTrue(all(request[0] == "GET" and request[2] is None for request in self.requests))
        self.assertFalse(self.token.exists())

    def test_connection_timeout_is_finite_and_reported_without_details(self):
        with patch.object(remote_grpc.http.client, "HTTPSConnection") as https:
            https.return_value.getresponse.side_effect = TimeoutError(TOKEN)
            with self.assertRaisesRegex(eng.No, "gateway /v1/discovery failed") as failure:
                remote_session.register(self.root)
        self.assertEqual(https.call_args.kwargs["timeout"], remote_grpc.TIMEOUT)
        self.assertGreater(remote_grpc.TIMEOUT, 0)
        self.assertNotIn(TOKEN, str(failure.exception))
        self.assertFalse(self.token.exists())


@unittest.skipUnless(grpc is not None, "needs optional grpcio and protobuf")
class Grpc(TLSHome):
    def setUp(self):
        super().setUp()
        self.token.write_text(TOKEN)
        self.token.chmod(0o600)

    def mount(self, handler, *, different_ca=False):
        pool = ThreadPoolExecutor(max_workers=2)
        self.addCleanup(pool.shutdown)
        server = grpc.server(pool)
        service, method = gateway_rpc.RPC_PATH.lstrip("/").split("/")
        server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
            service, {method: grpc.stream_stream_rpc_method_handler(handler)}),))
        cert, key = (self.other_cert, self.other_key) if different_ca else (self.cert, self.key)
        credentials = grpc.ssl_server_credentials(((key.read_bytes(), cert.read_bytes()),))
        port = server.add_secure_port("127.0.0.1:0", credentials)
        self.assertGreater(port, 0)
        server.start()
        self.addCleanup(lambda: server.stop(0).wait(3))
        self.replies["/v1/discovery"] = (200, json.dumps(remote_grpc.DISCOVERY | {"grpc_port": port}).encode(), {})

    def test_grpc_reuses_the_journal_and_dashboard_and_stops_on_fatal_error(self):
        calls, outcomes, authorizations, delays = [], [], [], []
        output = io.StringIO()

        def exchange(requests, context):
            authorizations.append(dict(context.invocation_metadata())["authorization"])
            hello = json.loads(gateway_rpc.decode(next(requests)))
            calls.append(hello)
            self.assertEqual(json.loads(gateway_rpc.decode(next(requests)))["who"], "ada")
            yield gateway_rpc.encode(b'{"type":"welcome","members":["ada"]}')
            if hello["dial"] == 1:
                query = dict(type="query", who="ada", id="1" * 32, seq=1)
                yield gateway_rpc.encode(json.dumps(query).encode())
                outcomes.append(json.loads(gateway_rpc.decode(next(requests))))
                context.abort(grpc.StatusCode.UNAVAILABLE, TOKEN)
            context.abort(grpc.StatusCode.UNAUTHENTICATED, TOKEN)

        def wait(_connector, delay):
            self.assertFalse(delays, "retried after permanent failure")
            delays.append(delay)

        self.mount(exchange)
        folder = self.root / "ada"
        folder.mkdir(mode=0o700)
        driver = SimpleNamespace(folder=folder, actions=("next",), look=lambda: dict(state="idle", session="demo"),
                                 poll=lambda _connector: None)
        with patch.dict(os.environ, PATH=os.defpath, grpc_proxy="http://127.0.0.1:1", no_grpc_proxy="", no_proxy=""), \
                patch.object(remote_session, "bound", return_value={"ada": driver}), \
                patch.object(remote_session, "_wait", side_effect=wait), patch("sys.stderr", output):
            with self.assertRaisesRegex(eng.No, "gateway refused") as failure:
                remote_session.dial(self.root, None)
        self.assertEqual([call["dial"] for call in calls], [1, 2])
        self.assertEqual(calls[0], {**calls[1], "dial": 1, "members": calls[0]["members"]})
        self.assertEqual(calls[1]["members"]["ada"]["last"], 1)
        self.assertEqual(outcomes[0]["result"], "unknown")
        self.assertEqual(authorizations, [f"Bearer {TOKEN}"] * 2)
        self.assertEqual(delays, [1])
        self.assertEqual([r[1] for r in self.requests], ["/v1/discovery"] * 2)
        self.assertNotIn(TOKEN, output.getvalue() + str(failure.exception))
        journal = json.loads((self.root / "journal.json").read_text())
        self.assertEqual((calls[1]["journal"], calls[1]["to"]), (journal["id"], "example/box"))
        dashboard = json.loads((self.root / "dashboard.json").read_text())
        self.assertEqual((dashboard["host"], dashboard["state"]), ("localhost", "stopped"))
        self.assertNotIn(TOKEN, json.dumps(dashboard))

    def test_private_token_is_required_before_the_first_connection(self):
        self.token.chmod(0o644)
        with self.assertRaisesRegex(eng.No, "private bearer in grpc.token"):
            remote_grpc.dialer(self.root, remote_grpc.settings(self.root))
        self.assertEqual(self.requests, [])

    def test_grpc_checks_its_own_certificate_before_opening_an_authenticated_call(self):
        exchange = unittest.mock.Mock(side_effect=AssertionError("opened an untrusted RPC"))
        self.mount(exchange, different_ca=True)
        start = remote_grpc.dialer(self.root, remote_grpc.settings(self.root))
        with self.assertRaisesRegex(eng.No, "gRPC TLS"):
            start(unittest.mock.Mock(), unittest.mock.Mock(side_effect=AssertionError("retried a TLS failure")))
        exchange.assert_not_called()

    def test_malformed_wire_data_is_refused_without_echo_or_retry(self):
        self.mount(lambda _requests, _context: iter((BytesValue(value=TOKEN.encode()).SerializeToString(),)))
        start = remote_grpc.dialer(self.root, remote_grpc.settings(self.root))
        with self.assertRaisesRegex(eng.No, "invalid gRPC message") as failure:
            start(lambda stream, _welcomed, _deadline: stream.read(3),
                  unittest.mock.Mock(side_effect=AssertionError("retried malformed data")))
        self.assertNotIn(TOKEN, str(failure.exception))

    def test_welcome_deadline_cancels_an_open_call(self):
        cancelled, delays = Event(), []

        def silent(_requests, context):
            context.add_callback(cancelled.set)
            cancelled.wait(3)
            return iter(())

        def talk(stream, _welcomed, deadline):
            while stream.read(.05) is not None:
                deadline()

        def wait(seconds):
            delays.append(seconds)
            raise KeyboardInterrupt

        self.mount(silent)
        start = remote_grpc.dialer(self.root, remote_grpc.settings(self.root))
        output = io.StringIO()
        with patch.object(remote_grpc, "WELCOME", .5), patch("sys.stderr", output), self.assertRaises(KeyboardInterrupt):
            start(talk, wait)
        self.assertTrue(cancelled.wait(2))
        self.assertEqual(delays, [2])
        self.assertIn("no answer from the central team", output.getvalue())
