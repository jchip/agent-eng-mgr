"""Bind agy snapshots to the process that ran the status line. A small program named agy stands in for the assistant."""
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eng"))
from agents import agy_owner
from agents.claude_probe import process_started

WRAPPER = ROOT / "eng/agents/statusline.py"
# Runs each line of its input with sh -c, as the assistant runs its status line.
FIXTURE = r"""
#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>
int main(void) {
    char line[4096];
    while (fgets(line, sizeof line, stdin)) {
        int status = 0;
        line[strcspn(line, "\n")] = 0;
        pid_t child = fork();
        if (!child) { execl("/bin/sh", "sh", "-c", line, (char *)0); _exit(126); }
        waitpid(child, &status, 0);
        printf("%d\n", WIFEXITED(status) ? WEXITSTATUS(status) : 128);
        fflush(stdout);
    }
}
"""


class Owner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.program = Path(temporary.name, "agy")
        if compiler := shutil.which("cc"):
            subprocess.run([compiler, "-x", "c", "-", "-o", str(cls.program)], input=FIXTURE, text=True, check=True, timeout=30)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project, self.other = self.team("sample project"), self.team("other project")

    def team(self, name):
        project = self.root / name
        (project / ".git").mkdir(parents=True)
        for folder in (project / ".temp", project / ".temp/eng-mgr"):
            folder.mkdir(mode=0o700)
        (project / ".temp/eng-mgr/team.json").write_text("{}")
        (project / ".temp/eng-mgr/team.json").chmod(0o600)
        return project

    def start(self, name="agy"):
        if not self.program.exists():
            self.skipTest("needs cc")
        program = self.program.with_name(name)
        if not program.exists():
            shutil.copy(self.program, program)
        process = subprocess.Popen([str(program)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        return process

    def payload(self, session, project=None, **extra):
        data = {"workspace": {"project_dir": str(project or self.project)}, "conversation_id": session, **extra}
        return b" \n" + json.dumps(data, indent=1).encode() + b"\n"

    def emit(self, process, data, *own, assistant="agy", shell=False, harness=None):
        """Return the output and status that this assistant gets from its status line."""
        source, target = self.root / "in", self.root / "out"
        source.write_bytes(data)
        words = [sys.executable, str(WRAPPER), assistant, *own]
        if harness:
            (self.root / "harness.py").write_text(harness)
            words.insert(1, str(self.root / "harness.py"))
        line = f"{shlex.join(words)} <{shlex.quote(str(source))} >{shlex.quote(str(target))} 2>&1"
        # exec leaves this program as the direct parent. Otherwise the shell stays between them.
        process.stdin.write(f"{line}; exit $?\n".encode() if shell else f"exec {line}\n".encode())
        process.stdin.flush()
        status = int(process.stdout.readline())
        return target.read_bytes(), status

    def status(self, project=None):
        return (project or self.project) / ".temp/eng-mgr/status"

    def owner(self, process, project=None):
        return self.status(project) / f"agy-{process.pid}.owner.json"

    def assert_owner(self, process, session, project=None):
        path = self.owner(process, project)
        self.assertEqual(json.loads(path.read_bytes()),
                         {"conversation_id": session, "birth": process_started(process.pid)})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_direct_and_shell_parents_own_the_unmodified_snapshot(self):
        for shell in (False, True):
            with self.subTest(shell=shell):
                agy, data = self.start(), self.payload(f"talk-{shell}")
                self.assertEqual(self.emit(agy, data, "cat; exit 29", shell=shell), (data, 29))
                self.assertEqual((self.status() / f"agy-talk-{shell}.json").read_bytes(), data)
                self.assert_owner(agy, f"talk-{shell}")

    def test_simultaneous_assistants_and_projects_stay_apart(self):
        first, second, third = self.start(), self.start(), self.start()
        self.emit(first, self.payload("one"))
        self.emit(second, self.payload("two"))
        self.emit(third, self.payload("one", self.other))
        self.emit(first, self.payload("three"))
        self.assert_owner(first, "three")
        self.assert_owner(second, "two")
        self.assert_owner(third, "one", self.other)
        self.assertEqual({p.name for p in self.status(self.other).iterdir()},
                         {"agy-one.json", self.owner(third).name})

    def test_a_cleared_conversation_invalidates_only_its_own_mapping(self):
        agy, peer = self.start(), self.start()
        self.emit(peer, self.payload("peer"))
        missing = json.dumps({"workspace": {"project_dir": str(self.project)}}).encode()
        for data in (self.payload(""), self.payload(None), missing):
            with self.subTest(data=data):
                before = self.payload("old")
                self.emit(agy, before)
                self.assert_owner(agy, "old")
                self.assertEqual(self.emit(agy, data, "cat"), (data, 0))
                self.assert_owner(agy, "")
                self.assertEqual((self.status() / "agy-old.json").read_bytes(), before)
        self.assert_owner(peer, "peer")
        self.assertFalse((self.status() / "agy-.json").exists())

    def test_a_new_assistant_can_start_without_a_conversation(self):
        agy = self.start()
        self.emit(agy, self.payload(""))
        self.assert_owner(agy, "")
        self.assertEqual(list(self.status().iterdir()), [self.owner(agy)])

    def test_only_a_verified_agy_gets_a_mapping(self):
        for name in ("agy-helper", "other"):
            process = self.start(name)
            for shell in (False, True):
                self.emit(process, self.payload("plain"), shell=shell)
        agy = self.start()
        data = json.dumps({"workspace": {"project_dir": str(self.project)}, "session_id": "talk"}).encode()
        self.emit(agy, data, assistant="claude")
        self.assertEqual({p.name for p in self.status().iterdir()}, {"agy-plain.json", "claude-talk.json"})

    def test_owner_failure_keeps_the_snapshot_and_the_user_status_line(self):
        for fault in ("agents.agy_owner.process_started', return_value=None", "agents.agy_owner.process', side_effect=OSError"):
            with self.subTest(fault=fault):
                agy, data = self.start(), self.payload("talk")
                harness = (f"import runpy, sys\nfrom unittest.mock import patch\nsys.path.insert(0, {str(ROOT / 'eng')!r})\n"
                           f"with patch('{fault}):\n    runpy.run_path(sys.argv.pop(1), run_name='__main__')\n")
                self.assertEqual(self.emit(agy, data, "cat; exit 3", harness=harness), (data, 3))
                self.assertEqual([p.name for p in self.status().iterdir()], ["agy-talk.json"])

    def test_a_linked_mapping_is_not_followed_or_replaced(self):
        agy, outside = self.start(), self.root / "outside"
        outside.write_bytes(b"outside")
        self.status().mkdir(mode=0o700)
        self.owner(agy).symlink_to(outside)
        data = self.payload("talk")
        self.assertEqual(self.emit(agy, data, "cat"), (data, 0))
        self.assertTrue(self.owner(agy).is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_a_parent_that_changes_while_its_birth_is_read_is_refused(self):
        with patch.object(agy_owner, "process_started", return_value=[1, 2]):
            for seen, expected in (([7, 7], (7, [1, 2])), ([7, None], None), ([7, 8], None), ([None], None)):
                with self.subTest(seen=seen), patch.object(agy_owner, "agy_parent", side_effect=seen):
                    self.assertEqual(agy_owner.owner(), expected)

    def test_only_one_shell_may_stand_between(self):
        table = {2: ("sh", 3), 3: ("sh", 4), 4: ("agy", 1), 5: ("sh", 4), 6: ("python3", 4)}
        with patch.object(agy_owner, "process", table.__getitem__):
            for parent, expected in ((4, 4), (5, 4), (2, None), (6, None)):
                with self.subTest(parent=parent), patch("os.getppid", return_value=parent):
                    self.assertEqual(agy_owner.agy_parent(), expected)

    def test_linux_process_record(self):
        class Record(io.StringIO):
            def fileno(self):
                return 9

        for name, user, expected in (("agy", 0, ("agy", 41)), ("a) S 7 (b", 0, ("a) S 7 (b", 41)), ("agy", 1, None)):
            with self.subTest(name=name, user=user), patch.object(sys, "platform", "linux"), \
                    patch("builtins.open", return_value=Record(f"42 ({name}) S 41 42 42 0\n")) as opened, \
                    patch("os.fstat", return_value=os.stat_result([0, 0, 0, 0, os.geteuid() + user, 0, 0, 0, 0, 0])):
                if expected:
                    self.assertEqual(agy_owner.process(42), expected)
                else:
                    self.assertRaises(OSError, agy_owner.process, 42)
                self.assertEqual(opened.call_args[0][0], "/proc/42/stat")


if __name__ == "__main__":
    unittest.main()
