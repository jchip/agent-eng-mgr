"""Remote members over ssh: the real client and a private sshd for one connection, or a stand-in for the failures of a network."""
import fcntl
import json
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

from test_eng import eng
from agents import remote_display, remote_ssh
from engine import chat, remote_hub, remote_members
import test_remote_members

SSH, SSHD, KEYGEN = (shutil.which(name, path=os.environ.get("PATH", "") + ":/usr/sbin") for name in ("ssh", "sshd", "ssh-keygen"))
SERVER = """HostKey {0}/host
AuthorizedKeysFile {0}/authorized
StrictModes no
PasswordAuthentication no
KbdInteractiveAuthentication no
PidFile none
LogLevel ERROR
"""


class Remote(test_remote_members.Members):
    """Two roots: the team, and self.root for the other machine. Only ssh connects them."""

    def launch(self):
        self.far = self.root
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.server = Path(self.dir, "server")
        self.server.mkdir(mode=0o700)
        self.forced = f"{shlex.quote(sys.executable)} {shlex.quote(eng.__file__)} remote-serve box --dir {shlex.quote(self.team)}"
        for name in ("key", "known"):
            (self.root / name).write_text("")
        self.ssh()
        (self.root / "ssh.json").write_text(json.dumps(dict(
            host="central.example", user=os.environ.get("USER") or "nobody", identity=str(self.root / "key"),
            known_hosts=str(self.root / "known"), team="one", connector="box")))
        return self.connect()

    def ssh(self):
        """The stand-in runs the fixed command that belongs to the key, as sshd would."""
        self.script(f"cd / && exec env -i HOME={self.server} PATH={os.defpath} sh -c {shlex.quote('exec ' + self.forced)}")

    def script(self, *lines):
        file = self.bin / "new"
        file.write_text("\n".join(("#!/bin/sh", f"echo $$ >> {self.root}/dialed", f"printf '%s\\n' \"$@\" > {self.root}/argv", *lines, "")))
        file.chmod(0o700)
        file.replace(self.bin / "ssh")

    def connect(self):
        process = subprocess.Popen([sys.executable, eng.__file__, "remote-connect", str(self.root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, cwd="/", env=dict(HOME=str(self.root), PATH=str(self.bin) + ":" + os.defpath))
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        return process

    def dialed(self):
        return (self.root / "dialed").read_text().split()

    def until(self, read, seconds=12):
        end = time.monotonic() + seconds
        while not (result := read()):
            self.assertLess(time.monotonic(), end)
            time.sleep(.05)
        return result

    def lose(self):
        """The network goes away: no goodbye from either end."""
        count = len(self.dialed())
        os.kill(int(self.dialed()[-1]), signal.SIGKILL)
        return count

    def again(self, count):
        self.until(lambda: len(self.dialed()) > count and self.status()["presence"] == "online" and self.status()["state"] == "idle")

    def ends(self, text):
        """The connector stops by itself and says why."""
        self.assertNotEqual(self.central.wait(timeout=15), 0)
        said = self.central.stderr.read()
        self.assertIn(text, said)
        self.assertNotIn(self.team, said)
        return said

    def log(self):
        file = Path(self.team, "loop.log")
        return file.read_text() if file.exists() else ""


class Network(Remote):
    def dashboard_quits(self):
        master, slave = pty.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
            with subprocess.Popen([sys.executable, eng.__file__, "remote-dash", str(self.root)],
                                  stdin=slave, stdout=slave, stderr=slave,
                                  env=dict(PATH=os.defpath, HOME=str(self.root))) as dashboard:
                try:
                    output = b""
                    deadline = time.monotonic() + 5
                    while b"central.example" not in output:
                        self.assertLess(time.monotonic(), deadline)
                        if select.select([master], [], [], .1)[0]:
                            output += os.read(master, 4096)
                    os.write(master, b"q")
                    # Keep draining the pty. A whole frame can exceed its output buffer.
                    deadline = time.monotonic() + 5
                    while dashboard.poll() is None:
                        self.assertLess(time.monotonic(), deadline)
                        if select.select([master], [], [], .1)[0]:
                            os.read(master, 4096)
                    self.assertEqual(dashboard.returncode, 0)
                finally:
                    if dashboard.poll() is None:
                        dashboard.kill()
        finally:
            os.close(slave)
            os.close(master)

    def test_the_local_dashboard_keeps_observing_while_disconnected(self):
        self.start()

        def snapshot():
            return remote_display.read(self.root)

        self.until(lambda: snapshot().get("state") == "connected")
        contact = snapshot()["contact"]
        self.script("exit 255")
        count = self.lose()
        self.until(lambda: snapshot().get("state") == "disconnected")
        local = json.loads(self.registration.read_text())
        self.registration.write_text(json.dumps(dict(local, status="busy")))
        self.until(lambda: snapshot().get("members", {}).get("ada", {}).get("state") == "busy")
        self.assertEqual(snapshot()["contact"], contact)
        member = snapshot()["members"]["ada"]
        self.assertEqual((member["assistant"], member["model"], member["state"]), ("claude", "sample", "busy"))
        screen = subprocess.check_output(
            [sys.executable, eng.__file__, "remote-dash", str(self.root)],
            env=dict(PATH=os.defpath, HOME=str(self.root), ENG_DIR=str(self.worker), COLUMNS="120"), text=True, timeout=5)
        for shown in ("central.example", "central contact", "Members", "ada", "sample", "working", "1,234 tokens"):
            self.assertIn(shown, screen)
        self.assertNotIn(str(self.root), screen)
        self.assertNotIn(local["sessionId"], screen)
        self.ssh()
        self.until(lambda: len(self.dialed()) > count and snapshot().get("state") == "connected")
        self.assertGreater(snapshot()["contact"], contact)
        self.dashboard_quits()
        self.assertIsNone(self.central.poll())

    def test_a_lost_connection_comes_back_and_nothing_is_lost_or_doubled(self):
        self.start()
        first = self.status()["session"]
        with eng.data() as db:
            dm = chat.run(db, self.cfg, "lead", "dm", target="ada", body="hello")
        task = self.add(only=["ada"])
        self.cli("next")
        self.script("exit 255")
        count = self.lose()
        self.until(lambda: len(self.dialed()) > count)
        asking = subprocess.Popen([sys.executable, eng.__file__, "chat", "send", dm["id"], "from afar", "--dir", str(self.worker)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(PATH=os.defpath, HOME=str(self.root)))
        self.ssh()
        _, err = asking.communicate(timeout=25)
        self.assertEqual(asking.returncode, 0, err)
        self.assertEqual(self.status()["session"], first)
        self.lose()
        self.cli("report", str(task), "DONE", "done", "--file", self.file)
        with eng.data() as db:
            sent = [m["body"] for m in chat.run(db, self.cfg, "lead", "read", ref=dm["id"])["messages"]]
            self.assertEqual(eng.col(db, "SELECT count(*) FROM report WHERE task=?", task), [1])
        self.assertEqual((sent.count("from afar"), self.task(task)["state"]), (1, "DONE"))

    def test_an_action_without_an_answer_is_settled_by_the_next_connection(self):
        self.start()
        session = self.status()["session"]
        # The connection swallows the action: what central sends from now on does not arrive.
        self.script(f"{self.bin}/run | grep --line-buffered -v '\"action\"'")
        run = self.bin / "run"
        run.write_text(f"#!/bin/sh\necho $$ > {self.root}/swallowing\nexec {self.forced}\n")
        run.chmod(0o700)
        count = self.lose()
        self.again(count)
        with patch.object(remote_members, "WAIT", 1):
            ok, why = remote_members.deliver(eng.data, eng.team, self.cfg["remotes"], "ada", "next", session)
        self.assertEqual((ok, why), (False, "uncertain no answer yet"))
        self.ssh()
        count = len(self.dialed())
        os.kill(int((self.root / "swallowing").read_text()), signal.SIGKILL)
        self.again(count)
        item = self.until(self.settled)
        self.assertEqual((item["state"], item["reason"]), ("refused", "it never arrived"))

    def settled(self):
        with eng.data() as db:
            return next((a for a in remote_hub.load(db)["actions"]["ada"] if a["state"] != "sent"), None)

    def test_a_clean_end_is_noticed_at_once_on_both_sides(self):
        self.start()
        self.central.send_signal(signal.SIGINT)
        self.assertEqual(self.central.wait(timeout=8), 130)
        self.until(lambda: self.status()["presence"] == "offline", 3)
        self.assertNotIn("REMOTE", self.log())
        self.until(lambda: not self.serving())

    def serving(self):
        return subprocess.run(["pgrep", "-f", f"remote-serve box --dir {self.team}"], capture_output=True, text=True).stdout.split()

    def test_changed_settings_end_the_connection_and_the_next_one_uses_them(self):
        self.start()
        count = len(self.dialed())
        with eng.data():
            cfg = eng.team()
            cfg["remotes"]["box"]["members"]["ada"] = ["next"]
            eng.write(cfg)
        self.cfg = eng.team()
        self.again(count)
        self.assertIsNone(self.central.poll())
        with eng.data() as db:
            self.assertEqual(remote_hub.load(db)["members"]["ada"]["actions"], ["next"])

    def test_another_team_or_connector_is_refused_and_not_tried_again(self):
        self.start()
        self.stop()
        file = self.root / "ssh.json"
        right = json.loads(file.read_text())
        for wrong in (dict(team="other"), dict(connector="else")):
            with self.subTest(wrong=wrong):
                file.write_text(json.dumps({**right, **wrong}))
                count = len(self.dialed())
                self.central = self.connect()
                self.ends("this is another team or connector")
                self.assertEqual(len(self.dialed()), count + 1)
        self.assertIn("REMOTE box refused: this is another team or connector", self.log())
        self.assertEqual(self.status()["presence"], "offline")
        file.write_text(json.dumps(right))
        self.forced = self.forced.replace("remote-serve box", "remote-serve other")
        self.ssh()
        self.central = self.connect()
        self.ends("unknown connector")

    def test_other_output_a_command_or_an_error_never_passes_for_an_answer(self):
        self.start()
        self.stop()
        self.script("echo Welcome to this machine", f"exec {self.forced}")
        self.central = self.connect()
        self.ends("sent something else than messages")
        self.script(f"SSH_ORIGINAL_COMMAND=ls exec {self.forced}")
        self.central = self.connect()
        self.ends("this key takes no command")
        for text in remote_ssh.FATAL:
            self.script(f"echo '{text}.' >&2", "exit 255")
            self.central = self.connect()
            self.ends(text)
        count = len(self.dialed())
        self.script("echo 'ssh: connect to host central.example port 22: Connection refused' >&2", "exit 255")
        self.central = self.connect()
        self.until(lambda: len(self.dialed()) >= count + 2)
        self.central.send_signal(signal.SIGINT)
        self.assertIn("Connection refused. Next try in 2 s", self.central.communicate(timeout=8)[1])

    def test_a_crash_of_the_central_end_shows_nothing_and_is_tried_again(self):
        self.start()
        file = Path(self.team, "eng.db")
        count = len(self.dialed())
        moved = file.rename(Path(self.team, "moved.db"))
        file.write_text("no database")
        self.until(lambda: len(self.dialed()) > count)
        for name in ("eng.db-wal", "eng.db-shm"):
            Path(self.team, name).unlink(missing_ok=True)
        moved.rename(file)
        self.again(count)
        self.central.send_signal(signal.SIGINT)
        self.assertNotIn(self.team, self.central.communicate(timeout=8)[1])
        self.assertRegex(self.log(), "REMOTE box ended: [A-Z]")


class Rules(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        for name in ("key", "known"):
            (self.root / name).write_text("")
        self.cfg = dict(host="central.example", user="sample", port=2222, identity=str(self.root / "key"), known_hosts=str(self.root / "known"),
                        team="one", connector="box")

    def read(self, **change):
        (self.root / "ssh.json").write_text(json.dumps({**self.cfg, **change}))
        return remote_ssh.settings(self.root)

    def test_no_setting_can_become_an_option_or_weaken_a_check(self):
        argv = remote_ssh.command(self.read())
        self.assertEqual(argv[1:4], ["-F", "none", "-T"])   # not the user's settings
        self.assertEqual(argv[-6:], ["-p", "2222", "-l", "sample", "--", "central.example"])
        given = [argv[i + 1] for i, word in enumerate(argv) if word == "-o"]
        for needed in ("BatchMode=yes", "StrictHostKeyChecking=yes", "GlobalKnownHostsFile=none", "UpdateHostKeys=no", "IdentitiesOnly=yes",
                       "IdentityAgent=none", "PasswordAuthentication=no", "KbdInteractiveAuthentication=no", "ForwardAgent=no", "ClearAllForwardings=yes",
                       "PermitLocalCommand=no", "ProxyCommand=none", "ControlPath=none", f"UserKnownHostsFile={self.root}/known", f"IdentityFile={self.root}/key"):
            self.assertIn(needed, given)
        for change in (dict(host="-oProxyCommand=x"), dict(host="a b"), dict(host=""), dict(user="-l"), dict(user="a@b"), dict(port=0), dict(port=70000),
                       dict(port="22"), dict(identity="key"), dict(identity=str(self.root)), dict(identity="/missing"), dict(known_hosts="/x y"),
                       dict(known_hosts="/%d/x"), dict(known_hosts="~/.ssh/known_hosts"), dict(connector="a b"), dict(team=""), dict(options=["-v"])):
            with self.subTest(change=change), self.assertRaises(eng.No):
                self.read(**change)

    @unittest.skipUnless(SSH, "needs ssh")
    def test_the_installed_ssh_understands_the_options(self):
        argv = remote_ssh.command(self.read())
        shown = subprocess.run([argv[0], "-G", *argv[1:]], capture_output=True, text=True, timeout=10)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        for line in ("stricthostkeychecking true", "batchmode yes", "forwardagent no", "passwordauthentication no", "identitiesonly yes"):
            self.assertIn(line, shown.stdout.splitlines())

    def test_a_silent_end_and_a_stuck_ssh_are_bounded(self):
        with patch.object(remote_ssh, "WELCOME", .3):
            def talk(stream, welcomed, deadline):
                while stream.read(.05) is not None:
                    deadline()
            began = time.monotonic()
            self.assertEqual(remote_ssh.once(["/bin/sh", "-c", "trap '' TERM; sleep 30 & wait; sleep 30"], talk), (False, "no answer from the central team"))
            self.assertLess(time.monotonic() - began, 12)

    def test_the_central_end_leaves_a_silent_connection(self):
        from types import SimpleNamespace
        from cli import remote as cli
        ended = []
        link = SimpleNamespace(poll=lambda: None, close=lambda: ended.append(link.data), unchecked="open")
        silent = SimpleNamespace(read=lambda wait: time.sleep(.01) or ([] if time.monotonic() - began < 5 else self.fail("it stays")))
        began = time.monotonic()
        cli._run(link, silent, .1)
        self.assertEqual(ended, ["open"])

    def test_waits_grow_until_a_welcome(self):
        waits, results = [], iter([(False, "x")] * 7 + [(True, "x"), (False, "x"), None])
        with patch.object(remote_ssh, "once", side_effect=lambda *a: next(results) or self.fail("too often")), patch("sys.stderr"):
            def wait(seconds):
                waits.append(seconds)
                if len(waits) == 9:
                    raise KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                remote_ssh.dial(self.read(), None, wait)
        self.assertEqual(waits, [2, 5, 10, 30, 60, 60, 60, 1, 2])


@unittest.skipUnless(SSH and SSHD and KEYGEN, "needs OpenSSH with sshd")
class Real(Remote):
    """The tests of the pipe transport again, now with real keys, a real host check and a fixed command."""

    def ssh(self):
        for name in ("host", "other"):
            subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", str(self.server / name)], check=True, timeout=10)
        (self.root / "key").unlink()
        subprocess.run([KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", str(self.root / "key")], check=True, timeout=10)
        self.knows("host")
        self.authorize(self.root / "key.pub")
        (self.server / "config").write_text(SERVER.format(self.server))
        proxy = " ".join(map(shlex.quote, (sys.executable, str(Path(__file__).with_name("ssh_pair.py")), SSHD, "-i", "-f", str(self.server / "config"))))
        # For ssh the first value of an option counts, so only the way to the server changes.
        self.script(f"exec {SSH} -o ProxyCommand={shlex.quote(proxy)} \"$@\"")

    def knows(self, name):
        (self.root / "known").write_text("central.example " + " ".join((self.server / f"{name}.pub").read_text().split()[:2]) + "\n")

    def authorize(self, key):
        command = self.forced.replace('"', '\\"')
        (self.server / "authorized").write_text(f'restrict,command="{command}" {key.read_text()}')

    def test_a_changed_host_or_key_stops_the_connector(self):
        self.start()
        self.stop()
        for change, text in ((lambda: self.knows("other"), "Host key verification failed"), (lambda: (self.root / "known").write_text(""), "Host key verification failed"),
                             (lambda: (self.knows("host"), self.authorize(self.server / "other.pub")), "Permission denied")):
            with self.subTest(text=text):
                change()
                count = len(self.dialed())
                self.central = self.connect()
                said = self.ends(text)
                self.assertNotIn("PRIVATE KEY", said)
                self.assertEqual(len(self.dialed()), count + 1)

    def test_the_key_can_do_nothing_else(self):
        self.start()
        self.stop()
        argv = (self.root / "argv").read_text().split("\n")[:-1]
        ran = subprocess.run([str(self.bin / "ssh"), *argv, "touch", str(self.root / "made")], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        self.assertEqual(json.loads(ran.stdout), dict(type="refuse", reason="this key takes no command"))
        self.assertFalse((self.root / "made").exists())

    def test_a_lost_real_connection_comes_back(self):
        self.start()
        self.again(self.lose())
        task = self.add(only=["ada"])
        self.assertEqual([t["id"] for t in self.cli("next")["tasks"]], [task])

    test_stale_binding_claim_and_permissions_cannot_queue_a_wake = None     # over ssh a change starts a new connection
    test_requires_opt_in_and_an_exclusive_member = test_lost_notice_once_and_running_task_stays_assigned = None     # no connector in them
    test_replaced_session_has_no_claim_or_delivery = None


for name in dir(test_remote_members.Members):
    if name.startswith("test_"):
        setattr(Network, name, None)
del Remote

if __name__ == "__main__":
    unittest.main()
