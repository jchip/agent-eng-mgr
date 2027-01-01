"""Private loopback HTTPS gateway with a simulated RPC listener and no optional packages."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr
import http.client
import io
import json
from pathlib import Path
import secrets
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from gateway_fixture import OPENSSL, certificate
import test_eng
from agents import gateway_access as credentials, gateway_admin as admin
from domain.errors import No

LIST = "/v1/adapters"
INVITE = LIST + "/box/invite"
REVOKE = LIST + "/box/revoke"
REGISTER = "/v1/register"
ASK = {"team": "example", "connector": "box"}


@unittest.skipUnless(OPENSSL, "needs openssl for a temporary TLS certificate")
class Gateway(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.cert, cls.key = (path.read_text() for path in certificate(Path(temp.name), "local"))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.secret = secrets.token_urlsafe(32)
        self.state = self.root / "state"
        self.path = self.root / "settings"
        self.team()
        for name, value in (("admin", self.secret + "\n"), ("cert", self.cert), ("key", self.key)):
            path = self.root / name
            path.touch(mode=0o600)
            path.write_text(value)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.load_verify_locations(cadata=self.cert)
        with socket.socket() as first, socket.socket() as second:
            first.bind(("127.0.0.1", 0))
            second.bind(("127.0.0.1", 0))
            self.port, self.rpc_port = first.getsockname()[1], second.getsockname()[1]
        self.cfg = {key: str(self.root / key) for key in ("key", "cert", "admin", "state")}
        self.cfg.update(team=str(self.root), listen=f"127.0.0.1:{self.port}", grpc_port=self.rpc_port)
        self.path.write_text(json.dumps(self.cfg))

    def team(self, project="example", names=("box", "other")):
        cfg = dict(meta=dict(project=project), remotes={name: {} for name in names})
        (self.root / "team.json").write_text(json.dumps(cfg))

    @contextmanager
    def rpc(self, config, access):
        self.assertEqual(config, self.cfg)
        self.access = access
        self.in_rpc = True
        try:
            yield
        finally:
            self.in_rpc = False

    @contextmanager
    def serving(self, enabled=True):
        ready = threading.Event()
        serve = admin.Server.serve_forever

        def loop(server):
            self.server = server
            ready.set()
            serve(server, poll_interval=.02)

        self.in_rpc = False
        with patch.object(admin.Server, "serve_forever", loop), ThreadPoolExecutor(1) as pool:
            running = pool.submit(admin.run, self.path, self.rpc if enabled else None)
            if not ready.wait(3):
                running.result(1)
                self.fail("server failed to start")
            try:
                yield
            finally:
                self.server.shutdown()
                running.result(7)
        self.assertFalse(self.in_rpc)

    def client(self):
        return http.client.HTTPSConnection("127.0.0.1", self.port, timeout=3, context=self.tls)

    def call(self, path, token=None, body=None, status=200, method=None, **extra):
        conn = self.client()
        try:
            headers = {"Authorization": "Bearer " + token} if token else {}
            if isinstance(body, dict):
                body = json.dumps(body)
            method = method or ("GET" if path in (LIST, "/v1/discovery") else "POST")
            conn.request(method, path, body, {**headers, **extra})
            with conn.getresponse() as response:
                raw = response.read()
                if status is None:
                    return response.status
                self.assertEqual(response.status, status, path)
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
                if status == 401:
                    self.assertEqual(response.getheader("WWW-Authenticate"), "Bearer")
                if status != 200 and token:
                    self.assertNotIn(token.encode(), raw)
                return json.loads(raw)
        finally:
            conn.close()

    def invite(self):
        return self.call(INVITE, self.secret)["invite"]

    def enroll(self):
        return self.call(REGISTER, self.invite(), ASK)["token"]

    def refused(self, token, error=PermissionError):
        with self.assertRaises(error), self.access.claim(token, Mock()):
            self.fail("claim unexpectedly succeeded")

    def test_discovery_and_optional_listener(self):
        info = dict(version=1, register=REGISTER, rpc=None, grpc_port=None)
        with patch.object(admin.Server, "serve_forever"), self.assertRaisesRegex(No, "requires an RPC listener"):
            admin.run(self.path)
        with self.serving():
            self.assertTrue(self.in_rpc)
            self.assertEqual(self.call("/v1/discovery"), dict(info, rpc="/aem.v1.Adapter/Connect", grpc_port=self.rpc_port))
        self.path.write_text(json.dumps({k: v for k, v in self.cfg.items() if k != "grpc_port"}))
        for enabled in (False, True):
            with self.serving(enabled):
                self.assertFalse(self.in_rpc)
                self.assertEqual(self.call("/v1/discovery"), info)
                self.enroll()

    def test_only_admin_manages_and_secrets_are_not_logged_or_listed(self):
        logs = io.StringIO()
        with self.serving(), redirect_stderr(logs):
            token, invitation = self.enroll(), self.invite()
            for bad in (None, self.secret + "x", invitation, token):
                for path in (LIST, INVITE, REVOKE):
                    self.call(path, bad, status=401)
            with self.access.claim(token, Mock()) as name:
                self.assertEqual(name, "box")
                self.assertEqual(self.call(LIST, self.secret), {"adapters": [
                    dict(name="box", configured=True, active=True, invited=True, registered=True),
                    dict(name="other", configured=True, active=False, invited=False, registered=False)]})
            self.call("/" + invitation, self.secret, status=404)
            self.call(REGISTER, self.secret, ASK, 401)
            self.refused(self.secret)
            self.refused(invitation)
        for value in (self.secret, token, invitation):
            self.assertNotIn(value, self.state.read_text() + logs.getvalue())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_scoped_invite_superseded_expired_and_spent(self):
        with self.serving():
            old, current = self.invite(), self.invite()
            self.assertNotEqual(old, current)
            self.call(REGISTER, old, ASK, 401)
            for ask in (dict(ASK, team="other"), dict(ASK, connector="other")):
                self.call(REGISTER, current, ask, 403)
            with ThreadPoolExecutor(2) as pool:
                results = pool.map(lambda _: self.call(REGISTER, current, ASK, None), range(2))
                self.assertEqual(sorted(results), [200, 401])
            with patch.object(credentials.time, "time", return_value=1000) as clock:
                code = self.invite()
                clock.return_value = 1899
                self.assertTrue(self.call(LIST, self.secret)["adapters"][0]["invited"])
                clock.return_value = 1900
                self.assertFalse(self.call(LIST, self.secret)["adapters"][0]["invited"])
                self.call(REGISTER, code, ASK, 401)

    def test_only_configured_team_and_name_and_transient_settings_failure(self):
        with self.serving():
            for action in ("invite", "revoke"):
                self.call(f"{LIST}/absent/{action}", self.secret, status=404)
            token, code = self.enroll(), self.invite()
            self.team("different")
            self.refused(token)
            self.call(REGISTER, code, dict(ASK, team="different"), 401)
            (self.root / "team.json").write_text("{")
            self.refused(token, ConnectionError)
            self.call(LIST, self.secret, status=503)
            self.team(names=())
            self.refused(token)
            self.call(REGISTER, code, ASK, 403)
            self.assertFalse(self.call(LIST, self.secret)["adapters"][0]["configured"])
            self.call(REVOKE, self.secret)
            self.team()
            self.refused(token)

    def test_busy_rotation_revocation_and_claim_cleanup(self):
        with self.serving():
            cancel = Mock()
            token = self.enroll()
            with self.access.claim(token, cancel):
                self.refused(token, ConnectionError)
                cancel.assert_not_called()
                replacement = self.enroll()
                cancel.assert_called_once_with()
                self.refused(token)
                self.refused(replacement, ConnectionError)
            with self.assertRaises(RuntimeError), self.access.claim(replacement, Mock()):
                raise RuntimeError
            cancel.reset_mock()
            with self.access.claim(replacement, cancel):
                pending = self.invite()
                self.assertEqual(self.call(REVOKE, self.secret), {"revoked": True})
                cancel.assert_called_once_with()
                self.refused(replacement)
                self.call(REGISTER, pending, ASK, 401)
            self.assertFalse(self.call(LIST, self.secret)["adapters"][0]["active"])

    def test_single_server_restart_and_shutdown(self):
        cancel = Mock()
        with self.serving():
            token, pending = self.enroll(), self.invite()
            with self.assertRaises(BlockingIOError), credentials.locked(self.cfg):
                self.fail("another server got the lock")
            claim = self.access.claim(token, cancel)
            claim.__enter__()
        cancel.assert_called_once_with()
        claim.__exit__(None, None, None)
        self.refused(token, ConnectionError)
        with self.serving():
            self.assertTrue(self.call(LIST, self.secret)["adapters"][0]["registered"])
            with self.access.claim(token, Mock()) as name:
                self.assertEqual(name, "box")
            self.call(REGISTER, pending, ASK)
            self.refused(token)

    def test_state_digests_cannot_be_moved_to_another_name(self):
        with self.serving():
            token, pending = self.enroll(), self.invite()
        row = json.loads(self.state.read_text())["box"]
        self.state.write_text(json.dumps({"other": row}))
        with self.serving():
            self.refused(token)
            self.call(REGISTER, pending, dict(ASK, connector="other"), 401)

    def test_settings_and_private_files_fail_closed(self):
        def refused(**changes):
            self.path.write_text(json.dumps(dict(self.cfg, **changes)))
            with patch.object(admin.Server, "serve_forever"), self.assertRaises(No) as error:
                admin.run(self.path, rpc=lambda cfg, access: nullcontext())
            self.assertNotIn(self.secret, str(error.exception))
            self.assertNotIn(str(self.root), str(error.exception))

        for port in (True, None, 0, -1, 65536, "8000", self.port):
            refused(grpc_port=port)
        for listen in (":1234", "127.0.0.1", "127.0.0.1:65536"):
            refused(listen=listen)
        refused(aem=self.secret)
        refused(insecure=True)
        for field in ("state", "team", "key", "cert", "admin"):
            refused(**{field: "relative"})
        self.state.write_text("{}")
        for path in (self.state, self.root / "admin", self.root / "key"):
            path.chmod(0o644)
            refused()
            path.chmod(0o600)
            private = path.rename(self.root / "backup")
            path.symlink_to(private)
            refused()
            private.replace(path)
        for bad in ("[]", "null", '{"box":{"grant":"invalid"}}', "{}{}"):
            self.state.write_text(bad)
            refused()
        self.state.write_text("{}")
        (self.root / "admin").write_text("short")
        refused()

    def test_bounded_requests_and_no_redirects(self):
        with self.serving():
            code = self.invite()
            for bad in (dict(ASK, path="/"), {"team": "example"}, "[]", "{}{}",
                        '{"team":"example","team":"example","connector":"box"}', " " * 4097 + json.dumps(ASK)):
                self.call(REGISTER, code, bad, 400)
            for path in ("//v1/discovery", "/v1/../v1/discovery", "/v1/discovery/", "/v1/discovery?x"):
                self.call(path, method="GET", status=404)
            self.call(LIST, self.secret, status=401, authorization="Bearer " + self.secret)
            self.call(LIST, self.secret, status=431, padding="x" * 16500)
            self.call(REGISTER, code, ASK, 400, **{"Transfer-Encoding": "chunked"})
            self.call(REGISTER, code, ASK)

    def test_stalled_handshake_expires_without_stopping_another_request(self):
        with patch.object(admin, "TIMEOUT", 1), self.serving():
            with patch.object(self.server.slots, "acquire", return_value=False):
                with self.assertRaises((ssl.SSLError, ConnectionError)):
                    self.call("/v1/discovery")
            with socket.create_connection(("127.0.0.1", self.port), timeout=3) as stalled:
                self.call("/v1/discovery")
                self.assertEqual(stalled.recv(1), b"")

    def test_failed_writes_keep_prior_grant_but_revoke_immediately(self):
        with self.serving():
            token, code = self.enroll(), self.invite()
            original = self.state.read_bytes()
            cancel = Mock()
            with patch.object(credentials.os, "replace", side_effect=OSError(self.secret)):
                self.call(INVITE, self.secret, status=500)
                self.call(REGISTER, code, ASK, 500)
                with self.access.claim(token, cancel):
                    self.team(names=())
                    answer = self.call(REVOKE, self.secret, status=500)
                    self.assertIn("retry", answer["error"])
                    cancel.assert_called_once_with()
                self.team()
                self.refused(token)
                self.call(REGISTER, code, ASK, 401)
                self.assertEqual(self.state.read_bytes(), original)
            self.team(names=())
            self.call(REVOKE, self.secret)
            self.team()
        with self.serving():
            self.refused(token)

    def test_responses_and_cancellations_are_outside_the_lock(self):
        held = []
        send = admin.Handler._answer

        def writing(handler, *args):
            held.append(self.access.lock.locked())
            send(handler, *args)

        with self.serving(), patch.object(admin.Handler, "_answer", writing):
            with self.access.claim(self.enroll(), lambda: held.append(self.access.lock.locked())):
                self.call(LIST, self.secret)
                self.call(REVOKE, self.secret)
            self.assertEqual(held, [False] * 5)
