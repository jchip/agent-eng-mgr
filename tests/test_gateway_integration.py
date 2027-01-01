"""Remote members over HTTPS and gRPC on loopback: real commands, real TLS and a simulated session.

The connection tests need grpcio and protobuf, so run them with a Python that has both. Without them they are skipped."""
import importlib.util
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

from gateway_fixture import OPENSSL, certificate
from test_eng import Case, eng
from engine import remote_hub
import test_remote_members

def installed(name):
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


GRPC = installed("grpc") and installed("google.protobuf")


def private(path, text):
    path.touch(mode=0o600)
    path.write_text(text)


def free_ports():
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", 0))
        two.bind(("127.0.0.1", 0))
        return one.getsockname()[1], two.getsockname()[1]


class Server:
    """A gateway for the test's own team, started with the real command."""
    python = [sys.executable]

    def prepare(self, rpc=True):
        self.server = Path(self.dir, "gateway").resolve()
        self.server.mkdir(mode=0o700)
        self.cert, key = certificate(self.server, "cert")
        self.admin = secrets.token_urlsafe(32)
        private(self.server / "admin.token", self.admin)
        port, self.grpc_port = free_ports()
        self.origin = f"https://localhost:{port}"
        config = dict(listen=f"127.0.0.1:{port}", team=str(Path(self.team).resolve()), cert=str(self.cert), key=str(key),
                      admin=str(self.server / "admin.token"), state=str(self.server / "credentials.json"))
        if rpc:
            config["grpc_port"] = self.grpc_port
        private(self.server / "config.json", json.dumps(config))
        context = ssl.create_default_context(cafile=str(self.cert))
        self.https = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context))

    def command(self):
        return [*self.python, eng.__file__, "remote-gateway", str(self.server / "config.json")]

    def serve(self):
        with open(self.server / "log", "a") as log:
            self.gateway = subprocess.Popen(self.command(), stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd="/",
                                            env=dict(HOME=str(self.server), PATH=os.defpath))
        self.addCleanup(self.halt, self.gateway)
        end = time.monotonic() + 8
        while True:
            self.assertIsNone(self.gateway.poll(), (self.server / "log").read_text())
            try:
                return self.request("GET", "/v1/discovery", admin=False)
            except OSError:
                self.assertLess(time.monotonic(), end, "the gateway does not answer")
                time.sleep(.05)

    def halt(self, process):
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    def request(self, method, path, admin=True):
        headers = {"Authorization": "Bearer " + self.admin} if admin else {}
        request = urllib.request.Request(self.origin + path, method=method, headers=headers)
        with self.https.open(request, timeout=5) as reply:
            return json.loads(reply.read(65536) or b"{}")


@unittest.skipUnless(OPENSSL, "needs openssl")
class WithoutPackages(Server, Case):
    """-S leaves out all installed packages."""
    python = [sys.executable, "-S"]

    def test_without_a_grpc_port_it_serves_https_alone(self):
        self.prepare(rpc=False)
        found = self.serve()
        self.assertEqual((found["rpc"], found["grpc_port"]), (None, None))

    def test_a_grpc_port_without_the_packages_says_what_to_install(self):
        self.prepare()
        ran = subprocess.run(self.command(), capture_output=True, text=True, timeout=10, cwd="/",
                             env=dict(HOME=str(self.server), PATH=os.defpath))
        self.assertNotEqual(ran.returncode, 0)
        self.assertIn("grpcio", ran.stderr)
        self.assertNotIn("Traceback", ran.stderr)
        self.assertNotIn(self.admin, ran.stdout + ran.stderr)


@unittest.skipUnless(GRPC and OPENSSL, "needs grpcio, protobuf and openssl")
class Gateway(Server, test_remote_members.Members):
    def launch(self):
        self.prepare()
        self.assertEqual(self.serve()["grpc_port"], self.grpc_port)
        self.project = eng.team()["meta"]["project"]
        private(self.root / "grpc.json", json.dumps(dict(url=self.origin, ca=str(self.cert), team=self.project, connector="box")))
        self.invite = self.request("POST", "/v1/adapters/box/invite")["invite"]
        private(self.root / "grpc.invite", self.invite)
        self.register()
        return self.connect()

    def environment(self):
        return dict(HOME=str(self.root), PATH=os.defpath)

    def register(self, ok=True):
        ran = subprocess.run([sys.executable, eng.__file__, "remote-register", str(self.root)], capture_output=True,
                             text=True, timeout=15, cwd="/", env=self.environment())
        self.assertEqual(ran.returncode == 0, ok, ran.stderr)
        self.assertNotIn(self.invite, ran.stdout + ran.stderr)
        return ran

    def connect(self):
        process = subprocess.Popen([sys.executable, eng.__file__, "remote-connect", str(self.root)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd="/", env=self.environment())
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        return process

    def until(self, read, seconds=15):
        end = time.monotonic() + seconds
        while not read():
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)

    def refused(self, why="gateway refused the gRPC connection"):
        """The connector stops by itself, says why and shows no secret."""
        self.assertNotEqual(self.central.wait(timeout=20), 0)
        said = self.central.stderr.read()
        self.assertIn(why, said)
        for secret in (self.token(), self.invite, self.admin):
            self.assertNotIn(secret, said)

    def token(self):
        return (self.root / "grpc.token").read_text()

    def test_one_real_round_trip(self):
        self.start(timeout=15)
        self.assertEqual(self.status()["presence"], "online")
        self.assertEqual((self.root / "grpc.token").stat().st_mode & 0o777, 0o600)
        stored = (self.server / "credentials.json").read_text() + (self.server / "log").read_text()
        for secret in (self.token(), self.invite, self.admin):
            self.assertNotIn(secret, stored)
        task = self.add(only=["ada"])
        self.assertEqual([t["id"] for t in self.cli("next")["tasks"]], [task])
        self.cli("report", str(task), "DONE", "done", "--file", self.file)
        self.assertEqual(self.task(task)["state"], "DONE")

    def test_an_invite_works_only_once(self):
        self.start(timeout=15)
        token = self.token()
        self.assertIn("HTTP 401", self.register(ok=False).stderr)
        self.assertEqual(self.token(), token)

    def test_revocation_ends_the_stream_and_the_token(self):
        self.start(timeout=15)
        self.request("POST", "/v1/adapters/box/revoke")
        self.refused()
        self.until(lambda: self.status()["presence"] != "online")
        self.central = self.connect()
        self.refused()

    def test_a_restarted_gateway_takes_the_same_token(self):
        self.start(timeout=15)
        token = self.token()
        self.halt(self.gateway)
        self.until(lambda: self.status()["presence"] != "online")
        self.serve()
        self.until(lambda: self.status()["presence"] == "online", 30)
        self.assertEqual(self.token(), token)

    def second_adapter(self):
        """Another machine with ben, its own invitation and its own session."""
        home = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(home.cleanup)
        self.root, pid = Path(home.name).resolve(), os.getpid()
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.root / "member.sock"))
        (self.root / "member.sock").chmod(0o600)
        listener.listen()
        session = self.root / f".claude/sessions/{pid}.json"
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps(dict(json.loads(self.registration.read_text()), sessionId="second",
                                           messagingSocketPath=str(self.root / "member.sock"))))
        transcript = self.root / ".claude/projects/sample/second.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(self.transcript.read_text())
        private(self.root / "members.json", json.dumps(dict(ben=dict(pid=pid, session="second"))))
        private(self.root / "grpc.json", json.dumps(dict(url=self.origin, ca=str(self.cert), team=self.project, connector="other")))
        self.invite = self.request("POST", "/v1/adapters/other/invite")["invite"]
        private(self.root / "grpc.invite", self.invite)
        self.register()
        process = self.connect()
        self.addCleanup(self.halt, process)
        return process

    def online(self):
        with eng.data() as db:
            seen = remote_hub.status(db, self.cfg["remotes"], time.time())
        return {who for who in ("ada", "ben") if seen[who]["presence"] == "online"}

    def restart(self, back):
        self.halt(self.gateway)
        self.until(lambda: not self.online())
        self.serve()
        self.until(lambda: self.online() == back, 30)

    def works(self, root, who, other):
        """The member completes a new task of its own, and can't take one of the other adapter."""
        self.root, self.worker = root, root / who
        theirs, task = self.add(only=[other]), self.add(only=[who])
        self.cli("next", "--task", str(theirs), refused=True)
        self.assertEqual([t["id"] for t in self.cli("next")["tasks"]], [task])
        self.cli("report", str(task), "DONE", "done", "--file", self.file)
        self.assertEqual((self.task(task)["state"], self.task(theirs)["state"]), ("DONE", "READY"))
        self.edit(theirs, state="DROPPED")

    def test_two_adapters_stay_independent_after_a_restart_and_a_revocation(self):
        self.cfg["members"]["ben"].pop("pane")
        self.cfg["remotes"]["other"] = dict(host="third", members=dict(ben=["next", "inbox"]))
        eng.config("lead", json.dumps(self.cfg))
        self.start(timeout=15)
        one, token, invite = self.root, self.token(), self.invite
        second = self.second_adapter()
        two = self.root
        self.assertNotEqual(self.token(), token)
        self.until(lambda: self.online() == {"ada", "ben"})
        self.works(one, "ada", "ben")
        self.works(two, "ben", "ada")
        self.restart({"ada", "ben"})
        self.root, self.invite = one, invite
        self.request("POST", "/v1/adapters/box/revoke")
        self.refused()
        self.until(lambda: self.online() == {"ben"})
        self.works(two, "ben", "ada")
        self.restart({"ben"})       # the open stream alone would hide a lost credential
        self.assertIsNone(second.poll())

    def test_ssh_and_grpc_settings_together_are_refused(self):
        self.start(timeout=15)
        self.stop()
        private(self.root / "ssh.json", "{}")
        self.central = self.connect()
        self.refused("choose either")

    def test_another_certificate_authority_stops_the_connector(self):
        self.start(timeout=15)
        self.stop()
        other, _ = certificate(self.server, "other")
        private(self.root / "grpc.json", json.dumps(dict(url=self.origin, ca=str(other), team=self.project, connector="box")))
        self.central = self.connect()
        self.refused("failed TLS verification")
        # Registration checks the same authority, before it sends the invitation.
        self.invite = self.request("POST", "/v1/adapters/box/invite")["invite"]
        private(self.root / "grpc.invite", self.invite)
        self.assertIn("failed TLS verification", self.register(ok=False).stderr)


for name in dir(test_remote_members.Members):
    if name.startswith("test_"):
        setattr(Gateway, name, None)

if __name__ == "__main__":
    unittest.main()
