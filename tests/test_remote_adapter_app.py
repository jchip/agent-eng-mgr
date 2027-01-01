"""The connector app from a fresh shell, using a private terminal and an SSH stand-in."""
import json
from pathlib import Path
import shlex
import sys
import tempfile
import time
import unittest

from private_tmux import PrivateTmux
from agents.claude_socket import PROTOCOL
from agents.remote_display import read


PROGRAM = Path(__file__).resolve().parents[1] / "aem"
MEMBER = "worker"
PROMPT = "fixture-shell>"
SSH = """\
import json
import os
from pathlib import Path
import select
import sys

root = Path.home()
hello = json.loads(sys.stdin.readline())
if hello["type"] != "hello":
    sys.exit(1)
with (root / "dials").open("a") as attempts:
    print(hello["boot"], hello["dial"], file=attempts)
blocked = root / "offline"
if not blocked.exists():
    print(json.dumps(dict(type="welcome", members=list(hello["members"]))), flush=True)
while not blocked.exists():
    if select.select([0], [], [], .05)[0] and not os.read(0, 65536):
        sys.exit(0)
sys.exit(255)
"""


class RemoteAdapterApp(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.offline = self.root / "offline"
        self.transcript = self.root / "terminal.log"
        self.redirected = self.root / "headless.log"
        self.install_ssh()
        self.server = PrivateTmux(seconds=45, socket=self.root / "tmux.sock", env={
            "HOME": self.root, "ZDOTDIR": self.root, "XDG_CONFIG_HOME": self.root,
            "PS1": PROMPT + " ", "ENV": None, "BASH_ENV": None, "ENG_DIR": None,
        })
        self.addCleanup(self.server.close)
        self.pane = self.server.run("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "sample",
                                    "-x", "112", "-y", "24", "-c", str(self.root), "/bin/sh", "-i").strip()
        self.wait_for("the shell prompt", self.at_prompt)
        self.server.run("pipe-pane", "-O", "-t", self.pane, "cat > " + shlex.quote(str(self.transcript)))
        member, pid = self.server.run("new-window", "-d", "-P", "-F", "#{pane_id} #{pane_pid}",
                                      "-t", "sample:", "-n", MEMBER, "/bin/cat").split()
        self.member_pane, self.member_pid = member, int(pid)
        self.register_member()

    def install_ssh(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "ssh"
        stub.write_text(f"#!{sys.executable}\n{SSH}")
        stub.chmod(0o700)
        key, known = self.root / "key", self.root / "known"
        key.touch(mode=0o600)
        known.touch(mode=0o600)
        self.write_json("ssh.json", dict(host="central.invalid", user="fixture", identity=str(key),
                                         known_hosts=str(known), team="sample", connector="example"))

    def register_member(self):
        self.write_json("members.json", {MEMBER: dict(pid=self.member_pid, session="sample-session")})
        session = self.root / ".claude" / "sessions" / f"{self.member_pid}.json"
        session.parent.mkdir(parents=True)
        self.write_json(session, dict(pid=self.member_pid, sessionId="sample-session", procStart="fixture",
                                      status="idle", peerProtocol=PROTOCOL,
                                      messagingSocketPath=str(self.root / "unused.sock")))

    def write_json(self, path, payload):
        (self.root / path).write_text(json.dumps(payload))

    def screen(self):
        return self.server.run("capture-pane", "-p", "-t", self.pane)

    def at_prompt(self):
        return self.screen().strip().endswith(PROMPT)

    def wait_for(self, description, ready, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if result := ready():
                return result
            time.sleep(.05)
        output = self.redirected.read_text(errors="replace") if self.redirected.exists() else ""
        state = read(self.root).get("state")
        self.fail(f"Timed out waiting for {description}. Last connector state: {state}\n{self.screen()}\n{output}")

    def keys(self, *keys):
        self.server.run("send-keys", "-t", self.pane, *keys)

    def command(self, line):
        self.keys("-l", line)
        self.keys("Enter")

    def start(self, *options, redirected=False):
        path = shlex.quote(str(self.root / "bin"))
        command = "PATH=" + path + " " + shlex.join(
            [sys.executable, str(PROGRAM), "remote-connect", str(self.root), *options])
        if redirected:
            command += " < /dev/null > " + shlex.quote(str(self.redirected)) + " 2>&1"
        self.command(command)

    def board(self, state):
        def match():
            frame = self.screen()
            status = any(line.lstrip().startswith(f"{state} · central contact") for line in frame.splitlines())
            return frame if status and "Members" in frame and MEMBER in frame else None

        return self.wait_for(f"the Members pane while {state}", match)

    def stop(self, key):
        self.keys(key)
        self.wait_for("the shell prompt after stopping", self.at_prompt, seconds=5)
        self.assertEqual(read(self.root).get("state"), "stopped")
        member = self.server.run("display-message", "-p", "-t", self.member_pane, "#{pane_dead} #{pane_pid}")
        self.assertEqual(member.strip(), f"0 {self.member_pid}")

    def journal(self):
        return json.loads((self.root / "journal.json").read_text())

    def test_interactive_connect_retries_and_quits_back_to_the_shell(self):
        self.start()
        self.board("connected")
        original = self.journal()
        self.offline.touch()
        self.board("disconnected")
        self.keys("Space")
        self.wait_for("member details during retry", lambda: f"Member · {MEMBER}" in self.screen())
        self.keys("Escape")
        self.offline.unlink()
        self.board("connected")
        reconnected = self.journal()
        self.assertEqual((reconnected["id"], reconnected["boot"]), (original["id"], original["boot"]))
        dials = (self.root / "dials").read_text().splitlines()
        self.assertGreater(len(dials), 1)
        self.assertTrue(all(dial.startswith(f"{original['boot']} ") for dial in dials), dials)
        self.stop("q")

        self.start()
        self.board("connected")
        restarted = self.journal()
        self.assertEqual(restarted["id"], original["id"])
        self.assertEqual(restarted["boot"], original["boot"] + 1)
        self.stop("q")

    def check_headless(self, *options, redirected=False):
        self.start(*options, redirected=redirected)
        self.wait_for("a connected headless adapter", lambda: read(self.root).get("state") == "connected")
        self.assertFalse(self.at_prompt())
        self.stop("C-c")
        output = (self.redirected if redirected else self.transcript).read_bytes()
        self.assertNotIn(b"Members", output)
        self.assertNotIn(b"\x1b[?1049h", output)

    def test_explicit_headless_stays_headless_in_a_terminal(self):
        self.check_headless("--headless")

    def test_non_tty_connection_defaults_to_headless(self):
        self.check_headless(redirected=True)
