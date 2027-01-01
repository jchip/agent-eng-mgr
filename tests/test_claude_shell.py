"""The background command behind a `shell` reading, on disposable processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eng"))
from agents import claude_probe, claude_shell

# A fake assistant. Each argument is one child: task, plain (other file), grouped (stays in the parent's group).
_ASSISTANT = """
import subprocess, sys, time
folder = sys.argv[1]
children = []
for n, kind in enumerate(sys.argv[2:]):
    name = f"{folder}/tasks/t{n}.output" if kind != "plain" else f"{folder}/log{n}"
    with open(name, "w") as out:
        children.append(subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                         start_new_session=kind != "grouped"))
print(*[c.pid for c in children], flush=True)
sys.stdin.read()
for c in children:
    c.kill()
    c.wait()
"""


class ClaudeShellTest(unittest.TestCase):
    def assistant(self, *kinds):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name, f"claude-{os.getuid()}", "project", "01234567-89ab-cdef-0123-456789abcdef")
        (folder / "tasks").mkdir(parents=True)
        parent = subprocess.Popen([sys.executable, "-c", _ASSISTANT, str(folder), *kinds], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(parent.wait, 10)
        self.addCleanup(parent.stdout.close)
        self.addCleanup(parent.stdin.close)
        pids = [int(p) for p in parent.stdout.readline().split()]
        return parent.pid, claude_probe.process_started(parent.pid), pids

    def test_only_the_command_not_helpers(self):
        owner, birth, pids = self.assistant("grouped", "task", "plain")
        found = claude_shell.background(owner, birth)
        self.assertEqual(found["shell_pid"], pids[1])
        self.assertIs(type(found["shell_started_at"]), float)
        self.assertAlmostEqual(found["shell_started_at"], time.time(), delta=30)

    def test_no_command_or_two(self):
        for kinds in ((), ("grouped",), ("plain",), ("task", "task")):
            owner, birth, _ = self.assistant(*kinds)
            self.assertEqual(claude_shell.background(owner, birth), {}, kinds)

    def test_stale_or_unrelated_owner(self):
        owner, birth, _ = self.assistant("task")
        self.assertEqual(claude_shell.background(owner, [birth[0], 0] if sys.platform == "darwin" else [birth[0], "0"]), {})
        self.assertEqual(claude_shell.background(os.getpid(), claude_probe.process_started(os.getpid())), {})

    def test_unavailable_evidence(self):
        owner, birth, pids = self.assistant("task")
        for broken in (dict(side_effect=subprocess.TimeoutExpired("lsof", 1)), dict(side_effect=OSError),
                       dict(return_value={})):
            with patch.object(claude_shell, "_outputs", **broken):
                self.assertEqual(claude_shell.background(owner, birth), {})

    def reading(self, owner, status, written):
        s = dict(pid=owner, sessionId="fake", status=status, _registered_at=written)
        return claude_probe.claude(lambda seat: [("pane", 0, s)],
                                   lambda pane, s: claude_probe.model_process(claude_probe.process_started, pane, s),
                                   lambda file: {}, "pane", lambda pid: ("pane", 0))

    def test_reading(self):
        owner, _, pids = self.assistant("task")
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            self.assertEqual(self.reading(owner, "shell", time.time())["shell_pid"], pids[0])
            for status, written in (("busy", time.time()), ("idle", time.time()), ("shell", 1.0)):
                self.assertNotIn("shell_pid", self.reading(owner, status, written))

    def test_malformed_identity_keeps_the_reading(self):
        s = dict(pid=os.getpid(), sessionId="fake", status="shell", _registered_at=time.time())
        for identity in ([1], [1, None], [1, []], [1, ["x", "y"]], 7):
            with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
                out = claude_probe.claude(lambda seat: [("pane", 0, s)], lambda pane, s: identity, lambda file: {},
                                          "pane", lambda pid: ("pane", 0))
            self.assertEqual(out["state"], "shell", identity)
            self.assertNotIn("shell_pid", out)


if __name__ == "__main__":
    unittest.main()
